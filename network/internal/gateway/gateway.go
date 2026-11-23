package gateway

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"mime"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"path"
	"regexp"
	"strings"
	"sync"
	"time"

	"breakoutdesk/network/internal/egress"
	"breakoutdesk/network/internal/tgauth"
	"breakoutdesk/network/web"
	"github.com/coder/websocket"
)

type Descriptor struct {
	Version         int    `json:"version"`
	ProtocolVersion int    `json:"protocol_version"`
	FrontendURL     string `json:"frontend_url"`
	EgressURL       string `json:"egress_url"`
	MiniAppURL      string `json:"miniapp_url"`
}

type Runtime struct {
	Descriptor Descriptor
	config     Config
	ctx        context.Context
	cancel     context.CancelFunc
	once       sync.Once
	frontend   *http.Server
	egress     *http.Server
	forwarder  *egress.Handler
	listeners  []net.Listener
	backend    *http.Client
	proxy      *httputil.ReverseProxy
	auth       *tgauth.Manager
	miniOrigin string
	miniHost   string
	localHost  string
	assets     fs.FS
	wsMu       sync.Mutex
	wsCount    int
}

var miniMethods = words(`get_state bootstrap get_strategies get_history trading_settings risk_profiles executor_settings onboarding_state exchange_orders autobot_preview start_autobot stop_autobot pause_entries start_analysis exchange_preview exchange_confirm exchange_cancel exchange_enable select_risk_profile save_risk_profile reset_risk_profile save_policy strategy_parameters save_strategy_parameters reset_strategy_parameters refresh_walt_account`)
var miniRead = words(`get_state bootstrap get_strategies get_history trading_settings risk_profiles executor_settings onboarding_state exchange_orders autobot_preview strategy_parameters`)
var staticNames = words(`index.html app.js styles.css transport.js analysis.css analysis.js decision_league.css decision_league.js desk.css desk.js exchange.css exchange.js heatmap.js lightweight-charts.standalone.production.js product_ui.css product_ui.js strategy_picker.css strategy_picker.js workbench.css workbench.js TRADINGVIEW-LICENSE.txt TRADINGVIEW-NOTICE.txt`)
var noncePattern = regexp.MustCompile(`^[A-Za-z0-9_-]{16,80}$`)

func words(value string) map[string]bool {
	result := make(map[string]bool)
	for _, word := range strings.Fields(value) {
		result[word] = true
	}
	return result
}

func Start(config Config) (_ *Runtime, err error) {
	if err := config.Validate(); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithCancel(context.Background())
	r := &Runtime{config: config, ctx: ctx, cancel: cancel, assets: web.MiniAppFS()}
	defer func() {
		if err != nil {
			r.Close(context.Background())
		}
	}()
	frontend, err := net.Listen("tcp4", config.Listen)
	if err != nil {
		return nil, errors.New("frontend listener unavailable")
	}
	r.listeners = append(r.listeners, frontend)
	private, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return nil, errors.New("egress listener unavailable")
	}
	r.listeners = append(r.listeners, private)
	r.Descriptor = Descriptor{Version: 1, ProtocolVersion: 1,
		FrontendURL: "http://" + frontend.Addr().String(), EgressURL: "http://" + private.Addr().String()}
	r.miniOrigin = r.Descriptor.FrontendURL
	if config.PublicOrigin != "" {
		r.miniOrigin = config.PublicOrigin
	}
	r.Descriptor.MiniAppURL = r.miniOrigin + "/miniapp/"
	r.localHost = frontend.Addr().String()
	originURL, _ := url.Parse(r.miniOrigin)
	r.miniHost = originURL.Host
	r.auth, err = tgauth.New(config.TelegramToken, config.OwnerID, r.miniOrigin)
	if err != nil {
		return nil, errors.New("telegram authorization configuration invalid")
	}
	transport := &http.Transport{Proxy: nil, ResponseHeaderTimeout: 20 * time.Second,
		DialContext:         (&net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		MaxIdleConnsPerHost: 8, IdleConnTimeout: 60 * time.Second}
	r.backend = &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error {
		return errors.New("backend redirect disabled")
	}}
	backendURL, _ := url.Parse(config.BackendURL)
	r.proxy = &httputil.ReverseProxy{
		Director: func(request *http.Request) {
			request.URL.Scheme, request.URL.Host = backendURL.Scheme, backendURL.Host
			request.Host = r.localHost
			for name := range request.Header {
				lower := strings.ToLower(name)
				if strings.HasPrefix(lower, "x-breakout-") && lower != "x-breakout-csrf" && lower != "x-breakout-request" {
					request.Header.Del(name)
				}
			}
			for _, name := range []string{"Forwarded", "X-Forwarded-Host", "X-Forwarded-Proto"} {
				request.Header.Del(name)
			}
			// A nil value prevents ReverseProxy from appending its own forwarded chain.
			request.Header["X-Forwarded-For"] = nil
			request.Header.Del("Idempotency-Key")
			request.Header.Del("X-Idempotency-Key")
		},
		Transport: transport, ErrorLog: egress.QuietLogger(),
		ErrorHandler: func(writer http.ResponseWriter, request *http.Request, err error) {
			failure(writer, http.StatusBadGateway, "Локальный исполнитель недоступен")
		},
		FlushInterval: -1,
	}
	forwarder := egress.New(config.EgressToken, config.TelegramToken)
	r.forwarder = forwarder
	forwarder.Control = r.telegramControl(forwarder)
	forwarder.Register = r.telegramEgressControl(forwarder)
	r.frontend = r.server(r)
	r.egress = r.server(forwarder)
	for index, server := range []*http.Server{r.frontend, r.egress} {
		listener := r.listeners[index]
		go func() {
			if err := server.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
				r.cancel()
			}
		}()
	}
	return r, nil
}

func (r *Runtime) server(handler http.Handler) *http.Server {
	return &http.Server{Handler: handler, ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout: 60 * time.Second, MaxHeaderBytes: 32768, ErrorLog: egress.QuietLogger(),
		BaseContext: func(net.Listener) context.Context { return r.ctx }}
}

func (r *Runtime) Done() <-chan struct{} { return r.ctx.Done() }

func (r *Runtime) Close(ctx context.Context) {
	r.once.Do(func() {
		r.cancel()
		shutdown, cancel := context.WithTimeout(ctx, 3*time.Second)
		defer cancel()
		for _, server := range []*http.Server{r.frontend, r.egress} {
			if server != nil {
				_ = server.Shutdown(shutdown)
				_ = server.Close()
			}
		}
		for _, listener := range r.listeners {
			_ = listener.Close()
		}
		if r.backend != nil {
			r.backend.CloseIdleConnections()
		}
		if r.forwarder != nil {
			r.forwarder.Close()
		}
		if r.auth != nil {
			_ = r.auth.Update("", 0, false)
		}
	})
}

func failure(w http.ResponseWriter, status int, message string) {
	respond(w, status, map[string]any{"ok": false, "message": message})
}

func respond(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}

func decode(w http.ResponseWriter, request *http.Request, target any, limit int64) error {
	mediaType, _, mediaErr := mime.ParseMediaType(request.Header.Get("Content-Type"))
	if mediaErr != nil || mediaType != "application/json" || len(request.Header.Values("Content-Type")) != 1 {
		return errors.New("JSON required")
	}
	raw, err := io.ReadAll(http.MaxBytesReader(w, request.Body, limit))
	if err != nil || uniqueJSON(raw) != nil {
		return errors.New("request too large")
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil {
		return errors.New("invalid request")
	}
	var extra any
	if decoder.Decode(&extra) != io.EOF {
		return errors.New("invalid request")
	}
	return nil
}

func (r *Runtime) ServeHTTP(w http.ResponseWriter, request *http.Request) {
	if egress.BufferSmallBody(w, request) != nil {
		w.Header().Set("Connection", "close")
		failure(w, http.StatusBadRequest, "Не удалось прочитать запрос")
		return
	}
	if request.URL.RawPath != "" || strings.Contains(request.URL.Path, "\\") ||
		path.Clean(request.URL.Path) != strings.TrimSuffix(request.URL.Path, "/") && request.URL.Path != "/" {
		failure(w, http.StatusNotFound, "Ресурс недоступен")
		return
	}
	mini := strings.HasPrefix(request.URL.Path, "/miniapp/") || strings.HasPrefix(request.URL.Path, "/mini/v1/")
	if mini {
		if request.Host != r.miniHost && request.Host != r.localHost {
			failure(w, http.StatusForbidden, "Недопустимый адрес приложения")
			return
		}
		if strings.HasPrefix(request.URL.Path, "/miniapp/") {
			r.asset(w, request)
		} else {
			r.mini(w, request)
		}
		return
	}
	if request.Host != r.localHost {
		failure(w, http.StatusForbidden, "Локальный интерфейс недоступен")
		return
	}
	allowed := request.URL.Path == "/" || staticNames[strings.TrimPrefix(request.URL.Path, "/")] ||
		strings.HasPrefix(request.URL.Path, "/launch/") || strings.HasPrefix(request.URL.Path, "/api/v1/")
	if !allowed || strings.HasPrefix(request.URL.Path, "/internal") {
		failure(w, http.StatusNotFound, "Ресурс недоступен")
		return
	}
	request.Body = http.MaxBytesReader(w, request.Body, egress.MaxBody)
	r.proxy.ServeHTTP(w, request)
}

func (r *Runtime) asset(w http.ResponseWriter, request *http.Request) {
	if request.Method != http.MethodGet && request.Method != http.MethodHead || request.URL.RawQuery != "" {
		failure(w, http.StatusMethodNotAllowed, "Ресурс недоступен")
		return
	}
	name := strings.TrimPrefix(request.URL.Path, "/miniapp/")
	if name == "" {
		name = "index.html"
	}
	if path.Base(name) != name || strings.HasPrefix(name, ".") {
		failure(w, http.StatusNotFound, "Ресурс недоступен")
		return
	}
	content, err := fs.ReadFile(r.assets, name)
	if err != nil {
		failure(w, http.StatusNotFound, "Ресурс недоступен")
		return
	}
	w.Header().Set("Content-Type", mime.TypeByExtension(path.Ext(name)))
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("Content-Security-Policy", "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'")
	if request.Method == http.MethodGet {
		_, _ = w.Write(content)
	}
}

func (r *Runtime) mini(w http.ResponseWriter, request *http.Request) {
	if request.URL.RawQuery != "" || request.Header.Get("Origin") != r.miniOrigin ||
		len(request.Header.Values("Origin")) != 1 {
		failure(w, http.StatusForbidden, "Недопустимый источник запроса")
		return
	}
	switch {
	case request.URL.Path == "/mini/v1/session" && request.Method == http.MethodPost:
		var input struct {
			InitData string `json:"init_data"`
		}
		if decode(w, request, &input, 16384) != nil {
			failure(w, http.StatusBadRequest, "Проверьте данные Telegram")
			return
		}
		session, err := r.auth.CreateSession(input.InitData)
		if err != nil {
			if errors.Is(err, tgauth.ErrRateLimit) {
				failure(w, http.StatusTooManyRequests, "Слишком много запросов авторизации")
				return
			}
			failure(w, http.StatusUnauthorized, "Откройте приложение из своего Telegram-бота")
			return
		}
		respond(w, http.StatusOK, map[string]any{"ok": true, "result": session})
	case strings.HasPrefix(request.URL.Path, "/mini/v1/rpc/") && request.Method == http.MethodPost:
		r.rpc(w, request)
	case request.URL.Path == "/mini/v1/events" && request.Method == http.MethodGet:
		r.events(w, request)
	default:
		failure(w, http.StatusNotFound, "Действие недоступно")
	}
}

func bearer(request *http.Request) string {
	values := request.Header.Values("Authorization")
	if len(values) != 1 || !strings.HasPrefix(values[0], "Bearer ") {
		return ""
	}
	return strings.TrimPrefix(values[0], "Bearer ")
}

func (r *Runtime) rpc(w http.ResponseWriter, request *http.Request) {
	method := strings.TrimPrefix(request.URL.Path, "/mini/v1/rpc/")
	if !miniMethods[method] {
		failure(w, http.StatusForbidden, "Действие недоступно в Telegram")
		return
	}
	token := bearer(request)
	var err error
	if miniRead[method] {
		_, err = r.auth.Authorize(token)
	} else {
		nonce := request.Header.Get("X-Breakout-Request")
		if len(request.Header.Values("X-Breakout-Request")) != 1 || !noncePattern.MatchString(nonce) {
			failure(w, http.StatusBadRequest, "Нужен новый запрос подтверждения")
			return
		}
		if method == "stop_autobot" {
			_, err = r.auth.AuthorizeStop(token, nonce)
		} else {
			_, err = r.auth.AuthorizeWrite(token, nonce)
		}
	}
	if err != nil {
		if errors.Is(err, tgauth.ErrReplay) {
			failure(w, http.StatusConflict, "Запрос уже использован; проверьте результат")
			return
		}
		if errors.Is(err, tgauth.ErrRateLimit) {
			failure(w, http.StatusTooManyRequests, "Слишком много запросов")
			return
		}
		failure(w, http.StatusUnauthorized, "Сессия Telegram истекла")
		return
	}
	var input struct {
		Args []json.RawMessage `json:"args"`
	}
	if decode(w, request, &input, egress.MaxBody) != nil || input.Args == nil || len(input.Args) > 8 {
		failure(w, http.StatusBadRequest, "Проверьте параметры действия")
		return
	}
	content, err := r.internal(request.Context(), method, input.Args)
	if err != nil {
		failure(w, http.StatusBadGateway, "Исполнитель недоступен; операция не повторялась")
		return
	}
	if _, err := r.auth.CheckSession(token); err != nil {
		failure(w, http.StatusUnauthorized, "Сессия отозвана; проверьте результат операции после входа")
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	_, _ = w.Write(content)
}

func (r *Runtime) internal(ctx context.Context, method string, args []json.RawMessage) ([]byte, error) {
	content, err := json.Marshal(map[string]any{"args": args})
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, r.config.BackendURL+"/internal/go/rpc/"+method, bytes.NewReader(content))
	if err != nil {
		return nil, err
	}
	request.Host = r.localHost
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("X-Breakout-Internal", r.config.BackendToken)
	var nonce [24]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return nil, err
	}
	request.Header.Set("X-Breakout-Request", hex.EncodeToString(nonce[:]))
	request.GetBody = nil
	response, err := r.backend.Do(request)
	if err != nil {
		return nil, errors.New("backend unavailable")
	}
	defer response.Body.Close()
	content, err = io.ReadAll(io.LimitReader(response.Body, egress.MaxBody+1))
	if err != nil || len(content) > egress.MaxBody || response.StatusCode != http.StatusOK || !json.Valid(content) {
		return nil, errors.New("backend response invalid")
	}
	return content, nil
}

func (r *Runtime) telegramControl(forwarder *egress.Handler) http.HandlerFunc {
	return func(w http.ResponseWriter, request *http.Request) {
		var input struct {
			Token      string `json:"token"`
			OwnerID    int64  `json:"owner_id"`
			Enabled    bool   `json:"enabled"`
			MiniAppURL string `json:"miniapp_url,omitempty"`
		}
		if decode(w, request, &input, 4096) != nil ||
			input.MiniAppURL != "" && input.MiniAppURL != r.Descriptor.MiniAppURL {
			failure(w, http.StatusBadRequest, "Проверьте настройки Telegram")
			return
		}
		if r.auth.Update(input.Token, input.OwnerID, input.Enabled) != nil {
			failure(w, http.StatusBadRequest, "Проверьте настройки Telegram")
			return
		}
		if input.Token != "" && forwarder.RegisterTelegram(input.Token) != nil {
			failure(w, http.StatusBadRequest, "Проверьте настройки Telegram")
			return
		}
		miniapp := ""
		if input.Enabled && r.config.PublicOrigin != "" {
			miniapp = r.Descriptor.MiniAppURL
		}
		respond(w, http.StatusOK, map[string]any{"ok": true, "result": map[string]any{"miniapp_url": miniapp}})
	}
}

func (r *Runtime) telegramEgressControl(forwarder *egress.Handler) http.HandlerFunc {
	return func(w http.ResponseWriter, request *http.Request) {
		var input struct {
			Token string `json:"token"`
		}
		if decode(w, request, &input, 4096) != nil || forwarder.RegisterTelegram(input.Token) != nil {
			failure(w, http.StatusBadRequest, "Проверьте токен Telegram")
			return
		}
		respond(w, http.StatusOK, map[string]any{"ok": true, "result": map[string]any{"registered": true}})
	}
}

func (r *Runtime) events(w http.ResponseWriter, request *http.Request) {
	r.wsMu.Lock()
	if r.wsCount >= 8 {
		r.wsMu.Unlock()
		failure(w, http.StatusTooManyRequests, "Слишком много соединений")
		return
	}
	r.wsCount++
	r.wsMu.Unlock()
	defer func() { r.wsMu.Lock(); r.wsCount--; r.wsMu.Unlock() }()
	connection, err := websocket.Accept(w, request, &websocket.AcceptOptions{InsecureSkipVerify: true})
	if err != nil {
		return
	}
	defer connection.CloseNow()
	connection.SetReadLimit(4096)
	ctx, cancel := context.WithCancel(request.Context())
	defer cancel()
	authCtx, stop := context.WithTimeout(ctx, 5*time.Second)
	kind, message, err := connection.Read(authCtx)
	stop()
	var input struct {
		Token string `json:"token"`
	}
	decoder := json.NewDecoder(bytes.NewReader(message))
	decoder.DisallowUnknownFields()
	var extra any
	if err != nil || kind != websocket.MessageText || uniqueJSON(message) != nil || decoder.Decode(&input) != nil || decoder.Decode(&extra) != io.EOF {
		_ = connection.Close(websocket.StatusPolicyViolation, "Authorization required")
		return
	}
	if _, err := r.auth.Authorize(input.Token); err != nil {
		_ = connection.Close(websocket.StatusPolicyViolation, "Session expired")
		return
	}
	// CloseRead continuously reads control frames and rejects unsolicited client data.
	ctx = connection.CloseRead(ctx)
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		if _, err := r.auth.Authorize(input.Token); err != nil {
			_ = connection.Close(websocket.StatusPolicyViolation, "Session expired")
			return
		}
		content, err := r.internal(ctx, "get_state", []json.RawMessage{})
		if _, authErr := r.auth.CheckSession(input.Token); authErr != nil {
			_ = connection.Close(websocket.StatusPolicyViolation, "Session expired")
			return
		}
		if err != nil {
			content = []byte(`{"ok":false,"message":"Исполнитель недоступен"}`)
		}
		event, _ := json.Marshal(map[string]any{"type": "state", "data": json.RawMessage(content)})
		writeCtx, done := context.WithTimeout(ctx, 5*time.Second)
		err = connection.Write(writeCtx, websocket.MessageText, event)
		done()
		if err != nil {
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
