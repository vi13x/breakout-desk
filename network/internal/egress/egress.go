// Package egress owns the narrowly scoped external HTTP and market WebSocket transport.
package egress

import (
	"bufio"
	"bytes"
	"context"
	"crypto/subtle"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
)

const MaxBody = 8 << 20
const MaxTelegramTokens = 8

var telegramCredential = regexp.MustCompile(`^[0-9]{1,20}:[A-Za-z0-9_-]{20,200}$`)

var telegramMethods = map[string]bool{
	"getMe": true, "getWebhookInfo": true, "getUpdates": true, "sendMessage": true,
	"setMyCommands": true, "answerCallbackQuery": true, "setChatMenuButton": true,
}

type Handler struct {
	capability string
	client     *http.Client
	mu         sync.RWMutex
	telegram   []string
	// Control runs only after loopback, Origin and capability validation.
	Control  http.HandlerFunc
	Register http.HandlerFunc
}

func New(capability, telegramToken string) *Handler {
	handler := &Handler{capability: capability, client: NewClient()}
	if telegramToken != "" {
		_ = handler.RegisterTelegram(telegramToken)
	}
	return handler
}

func NewClient() *http.Client {
	transport := &http.Transport{
		Proxy: nil, DialContext: publicDial, ForceAttemptHTTP2: true,
		ResponseHeaderTimeout: 20 * time.Second, TLSHandshakeTimeout: 10 * time.Second,
		IdleConnTimeout: 90 * time.Second, MaxIdleConns: 32, MaxIdleConnsPerHost: 8,
	}
	return &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error {
		return errors.New("redirects disabled")
	}}
}

func publicDial(ctx context.Context, network, address string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(address)
	if err != nil || port != "443" {
		return nil, errors.New("upstream address denied")
	}
	addresses, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
	if err != nil || len(addresses) == 0 {
		return nil, errors.New("upstream resolution unavailable")
	}
	for _, address := range addresses {
		if !PublicIP(address) {
			return nil, errors.New("private upstream denied")
		}
	}
	dialer := &net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}
	var last error
	for _, address := range addresses {
		connection, err := dialer.DialContext(ctx, network, net.JoinHostPort(address.String(), port))
		if err == nil {
			return connection, nil
		}
		last = err
	}
	return nil, last
}

// PublicIP also excludes documentation, multicast and shared-address space.
func PublicIP(address netip.Addr) bool {
	address = address.Unmap()
	if !address.IsGlobalUnicast() || address.IsPrivate() || address.IsLoopback() || address.IsUnspecified() {
		return false
	}
	for _, prefix := range []string{
		"0.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "192.0.0.0/24", "192.0.2.0/24",
		"198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "240.0.0.0/4",
		"2001:db8::/32", "100::/64", "2001::/32", "2002::/16",
		"64:ff9b::/96", "64:ff9b:1::/48",
	} {
		if netip.MustParsePrefix(prefix).Contains(address) {
			return false
		}
	}
	return true
}

func (h *Handler) RegisterTelegram(token string) error {
	if !telegramCredential.MatchString(token) {
		return errors.New("invalid telegram egress credential")
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	for index, known := range h.telegram {
		if known == token {
			copy(h.telegram[index:], h.telegram[index+1:])
			h.telegram[len(h.telegram)-1] = ""
			h.telegram = h.telegram[:len(h.telegram)-1]
			break
		}
	}
	if len(h.telegram) >= MaxTelegramTokens {
		copy(h.telegram, h.telegram[1:])
		h.telegram[len(h.telegram)-1] = ""
		h.telegram = h.telegram[:len(h.telegram)-1]
	}
	h.telegram = append(h.telegram, token)
	return nil
}

func (h *Handler) ClearTelegram() {
	h.mu.Lock()
	for index := range h.telegram {
		h.telegram[index] = ""
	}
	h.telegram = nil
	h.mu.Unlock()
}

func (h *Handler) Close() {
	h.ClearTelegram()
	h.client.CloseIdleConnections()
}

func (h *Handler) allowed(method, raw string) (*url.URL, bool) {
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "https" || u.User != nil || u.Fragment != "" ||
		u.Opaque != "" || u.Port() != "" && u.Port() != "443" || u.Hostname() != strings.ToLower(u.Hostname()) {
		return nil, false
	}
	if strings.ContainsAny(raw, "\r\n\\#") || u.RawPath != "" {
		return nil, false
	}
	switch u.Hostname() {
	case "api.hyperliquid.xyz":
		return u, method == http.MethodPost && u.Path == "/info" && u.RawQuery == ""
	case "walletbot.me":
		return u, (method == http.MethodGet || method == http.MethodPost || method == http.MethodDelete) &&
			strings.HasPrefix(u.Path, "/")
	case "api.telegram.org":
		h.mu.RLock()
		defer h.mu.RUnlock()
		if method != http.MethodPost || u.RawQuery != "" {
			return nil, false
		}
		for _, token := range h.telegram {
			prefix := "/bot" + token + "/"
			if strings.HasPrefix(u.Path, prefix) && telegramMethods[strings.TrimPrefix(u.Path, prefix)] {
				return u, true
			}
		}
		return nil, false
	}
	return nil, false
}

func (h *Handler) authorized(r *http.Request) bool {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	ip, parseErr := netip.ParseAddr(host)
	return err == nil && parseErr == nil && ip.IsLoopback() && len(r.Header.Values("Origin")) == 0 &&
		len(r.Header.Values("X-Breakout-Egress")) == 1 && h.capability != "" &&
		subtle.ConstantTimeCompare([]byte(r.Header.Get("X-Breakout-Egress")), []byte(h.capability)) == 1
}

func reject(w http.ResponseWriter, status int) {
	w.Header().Del("Content-Length")
	w.Header().Del("Content-Encoding")
	w.Header().Del("Location")
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_, _ = io.WriteString(w, `{"ok":false,"message":"Network request unavailable"}`)
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if BufferSmallBody(w, r) != nil {
		w.Header().Set("Connection", "close")
		reject(w, http.StatusBadRequest)
		return
	}
	if !h.authorized(r) {
		reject(w, http.StatusForbidden)
		return
	}
	if r.URL.RawQuery != "" || r.URL.RawPath != "" {
		reject(w, http.StatusBadRequest)
		return
	}
	switch r.URL.Path {
	case "/v1/http":
		h.serveHTTP(w, r)
	case "/v1/ws/hyperliquid":
		h.serveWebSocket(w, r)
	case "/control/telegram":
		if r.Method != http.MethodPost || h.Control == nil {
			reject(w, http.StatusMethodNotAllowed)
			return
		}
		h.Control(w, r)
	case "/control/telegram-egress":
		if r.Method != http.MethodPost || h.Register == nil {
			reject(w, http.StatusMethodNotAllowed)
			return
		}
		h.Register(w, r)
	default:
		reject(w, http.StatusNotFound)
	}
}

// BufferSmallBody consumes only small, explicitly bounded TCP request bodies.
// Windows may reset a closing connection when an early denial leaves them unread.
// Restoring identical bytes preserves normal handlers and avoids retrying anything.
func BufferSmallBody(w http.ResponseWriter, r *http.Request) error {
	if r.Body == nil || r.ContentLength <= 0 || r.ContentLength > 64<<10 {
		return nil
	}
	controller := http.NewResponseController(w)
	_ = controller.SetReadDeadline(time.Now().Add(time.Second))
	original := r.Body
	content, err := io.ReadAll(io.LimitReader(original, (64<<10)+1))
	if err != nil || int64(len(content)) != r.ContentLength {
		r.Close = true
		return errors.New("small request body unavailable")
	}
	_ = controller.SetReadDeadline(time.Time{})
	_ = original.Close()
	r.Body = io.NopCloser(bytes.NewReader(content))
	return nil
}

func (h *Handler) serveHTTP(w http.ResponseWriter, r *http.Request) {
	if len(r.Header.Values("X-Breakout-Upstream")) != 1 {
		reject(w, http.StatusBadRequest)
		return
	}
	upstream, ok := h.allowed(r.Method, r.Header.Get("X-Breakout-Upstream"))
	if !ok {
		reject(w, http.StatusForbidden)
		return
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, MaxBody))
	if err != nil {
		reject(w, http.StatusRequestEntityTooLarge)
		return
	}
	out, err := http.NewRequestWithContext(r.Context(), r.Method, upstream.String(), strings.NewReader(string(body)))
	if err != nil {
		reject(w, http.StatusBadRequest)
		return
	}
	out.Header = r.Header.Clone()
	CleanHeaders(out.Header)
	out.Header.Del("Cookie")
	out.Header.Del("Origin")
	out.Header.Del("Referer")
	out.Header.Del("Idempotency-Key")
	out.Header.Del("X-Idempotency-Key")
	out.GetBody = nil // A POST must never gain a transport replay body.
	response, err := h.client.Do(out)
	if err != nil {
		if response != nil && response.Body != nil {
			_ = response.Body.Close()
		}
		reject(w, http.StatusBadGateway)
		return
	}
	defer response.Body.Close()
	if response.StatusCode >= 300 && response.StatusCode < 400 {
		reject(w, http.StatusBadGateway)
		return
	}
	CleanHeaders(response.Header)
	response.Header.Del("Set-Cookie")
	for key, values := range response.Header {
		for _, value := range values {
			w.Header().Add(key, value)
		}
	}
	w.Header().Set("Cache-Control", "no-store")
	if !strings.Contains(strings.ToLower(response.Header.Get("Content-Type")), "text/event-stream") {
		content, err := io.ReadAll(io.LimitReader(response.Body, MaxBody+1))
		if err != nil || len(content) > MaxBody {
			reject(w, http.StatusBadGateway)
			return
		}
		w.WriteHeader(response.StatusCode)
		_, _ = w.Write(content)
		return
	}
	w.Header().Del("Content-Length")
	w.WriteHeader(response.StatusCode)
	controller := http.NewResponseController(w)
	reader := bufio.NewReaderSize(response.Body, 32<<10)
	lineBytes := 0
	for {
		fragment, err := reader.ReadSlice('\n')
		lineBytes += len(fragment)
		if lineBytes > MaxBody {
			return
		}
		if len(fragment) > 0 {
			if _, writeErr := w.Write(fragment); writeErr != nil {
				return
			}
			_ = controller.Flush()
		}
		if err == bufio.ErrBufferFull {
			continue
		}
		lineBytes = 0
		if err != nil {
			return
		}
	}
}

// CleanHeaders strips hop-by-hop and private gateway capabilities in both directions.
func CleanHeaders(header http.Header) {
	for _, connection := range header.Values("Connection") {
		for _, key := range strings.Split(connection, ",") {
			header.Del(strings.TrimSpace(key))
		}
	}
	for key := range header {
		if strings.HasPrefix(strings.ToLower(key), "x-breakout-") {
			header.Del(key)
		}
	}
	for _, key := range []string{"Connection", "Proxy-Connection", "Keep-Alive", "Proxy-Authenticate", "Proxy-Authorization", "Te", "Trailer", "Transfer-Encoding", "Upgrade", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded"} {
		header.Del(key)
	}
}

func (h *Handler) serveWebSocket(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		reject(w, http.StatusMethodNotAllowed)
		return
	}
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	dialCtx, stopDial := context.WithTimeout(ctx, 20*time.Second)
	upstream, response, err := websocket.Dial(dialCtx, "wss://api.hyperliquid.xyz/ws", &websocket.DialOptions{HTTPClient: h.client})
	stopDial()
	if response != nil && response.Body != nil {
		_ = response.Body.Close()
	}
	if err != nil {
		reject(w, http.StatusBadGateway)
		return
	}
	defer upstream.CloseNow()
	client, err := websocket.Accept(w, r, &websocket.AcceptOptions{InsecureSkipVerify: true})
	if err != nil {
		return
	}
	defer client.CloseNow()
	upstream.SetReadLimit(MaxBody)
	client.SetReadLimit(MaxBody)
	Relay(ctx, cancel, client, upstream)
}

// Relay applies backpressure; no subscription or price message is silently dropped.
func Relay(ctx context.Context, cancel context.CancelFunc, first, second *websocket.Conn) {
	finished := make(chan struct{}, 2)
	go func() {
		ticker := time.NewTicker(20 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				for _, connection := range []*websocket.Conn{first, second} {
					pingCtx, done := context.WithTimeout(ctx, 10*time.Second)
					err := connection.Ping(pingCtx)
					done()
					if err != nil {
						cancel()
						return
					}
				}
			}
		}
	}()
	copyMessages := func(to, from *websocket.Conn) {
		defer func() { finished <- struct{}{} }()
		for {
			kind, message, err := from.Read(ctx)
			if err != nil {
				if websocket.CloseStatus(err) == websocket.StatusNormalClosure {
					_ = to.Close(websocket.StatusNormalClosure, "Peer closed")
				}
				return
			}
			writeCtx, done := context.WithTimeout(ctx, 20*time.Second)
			err = to.Write(writeCtx, kind, message)
			done()
			if err != nil {
				return
			}
		}
	}
	go copyMessages(first, second)
	go copyMessages(second, first)
	select {
	case <-finished:
		// One worker has already been consumed by this select.
		cancel()
		_ = first.CloseNow()
		_ = second.CloseNow()
		select {
		case <-finished:
		case <-time.After(time.Second):
		}
		return
	case <-ctx.Done():
	}
	cancel()
	_ = first.CloseNow()
	_ = second.CloseNow()
	// Read goroutines are interrupted by CloseNow and cannot outlive the relay.
	for range 2 {
		select {
		case <-finished:
		case <-time.After(time.Second):
			return
		}
	}
}

// QuietLogger prevents transport errors from logging credential-bearing URLs.
func QuietLogger() *log.Logger { return log.New(io.Discard, "", 0) }
