package gateway

import (
	"bufio"
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"
)

const testBot = "123456:abcdefghijklmnopqrstuvwxyzABCDE"

func testConfig(backend string) Config {
	return Config{BackendURL: backend, BackendToken: strings.Repeat("b", 40),
		EgressToken: strings.Repeat("e", 40), Listen: "127.0.0.1:0", TelegramToken: testBot, OwnerID: 321}
}

func startTest(t *testing.T, handler http.HandlerFunc) (*Runtime, *httptest.Server) {
	t.Helper()
	backend := httptest.NewServer(handler)
	t.Cleanup(backend.Close)
	runtime, err := Start(testConfig(backend.URL))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { runtime.Close(context.Background()) })
	return runtime, backend
}

func initData(owner int64) string {
	values := url.Values{"auth_date": {fmt.Sprint(time.Now().Unix())},
		"query_id": {"isolated-verification"}, "user": {fmt.Sprintf(`{"id":%d,"first_name":"Owner"}`, owner)}}
	check := "auth_date=" + values.Get("auth_date") + "\nquery_id=" + values.Get("query_id") + "\nuser=" + values.Get("user")
	key := hmac.New(sha256.New, []byte("WebAppData"))
	_, _ = key.Write([]byte(testBot))
	digest := hmac.New(sha256.New, key.Sum(nil))
	_, _ = digest.Write([]byte(check))
	values.Set("hash", hex.EncodeToString(digest.Sum(nil)))
	return values.Encode()
}

func request(t *testing.T, client *http.Client, method, endpoint, origin, token, nonce, body string) *http.Response {
	t.Helper()
	r, err := http.NewRequest(method, endpoint, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	r.Header.Set("Content-Type", "application/json")
	if origin != "" {
		r.Header.Set("Origin", origin)
	}
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	if nonce != "" {
		r.Header.Set("X-Breakout-Request", nonce)
	}
	response, err := client.Do(r)
	if err != nil {
		t.Fatal(err)
	}
	return response
}

func session(t *testing.T, runtime *Runtime) string {
	t.Helper()
	body, _ := json.Marshal(map[string]string{"init_data": initData(321)})
	response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/session",
		runtime.Descriptor.FrontendURL, "", "", string(body))
	defer response.Body.Close()
	var payload struct {
		OK     bool `json:"ok"`
		Result struct {
			Token string `json:"token"`
		} `json:"result"`
	}
	if json.NewDecoder(response.Body).Decode(&payload) != nil || !payload.OK || len(payload.Result.Token) != 43 {
		t.Fatalf("session unavailable: status %d", response.StatusCode)
	}
	return payload.Result.Token
}

func TestConfigRejectsNonLoopbackAndCredentialURLs(t *testing.T) {
	for _, backend := range []string{
		"http://localhost:1234", "http://127.0.0.2:1234", "http://127.0.0.1:1234/",
		"http://user:secret@127.0.0.1:1234", "http://127.0.0.1:1234?x=1", "https://127.0.0.1:1234",
		"http://192.168.1.1:1234", "http://127.0.0.1:0", "http://127.0.0.1:0012",
		"http://127.0.0.1:1234?", "http://127.0.0.1:1234#",
	} {
		t.Run(backend, func(t *testing.T) {
			c := testConfig(backend)
			if c.Validate() == nil {
				t.Fatal("unsafe backend accepted")
			}
		})
	}
	for _, listen := range []string{"0.0.0.0:0", "localhost:0", "[::]:0", "127.0.0.1:-1"} {
		c := testConfig("http://127.0.0.1:1234")
		c.Listen = listen
		if c.Validate() == nil {
			t.Fatal("unsafe listener accepted")
		}
	}
	for _, origin := range []string{"http://example.com", "https://user@example.com", "https://example.com/path", "https://example.com?x=1"} {
		c := testConfig("http://127.0.0.1:1234")
		c.PublicOrigin = origin
		if c.Validate() == nil {
			t.Fatal("unsafe origin accepted")
		}
	}
	if _, err := ParseConfig([]byte(`{"unknown":"credential"}`)); err == nil {
		t.Fatal("unknown config accepted")
	}
	raw, _ := json.Marshal(testConfig("http://127.0.0.1:1234"))
	if _, err := ParseConfig(append(raw, []byte(` {}`)...)); err == nil {
		t.Fatal("trailing config accepted")
	}
}

func TestDesktopProxyPreservesBoundaryAndDeniesInternalPaths(t *testing.T) {
	var mu sync.Mutex
	var received []*http.Request
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		received = append(received, r.Clone(context.Background()))
		mu.Unlock()
		_, _ = io.WriteString(w, `{"ok":true}`)
	})
	for _, resource := range []string{"/", "/app.js", "/launch/opaque", "/api/v1/state"} {
		response := request(t, http.DefaultClient, "GET", runtime.Descriptor.FrontendURL+resource,
			runtime.Descriptor.FrontendURL, "", "", "")
		_ = response.Body.Close()
		if response.StatusCode != 200 {
			t.Fatalf("desktop %s: %d", resource, response.StatusCode)
		}
	}
	for _, resource := range []string{"/internal/go/rpc/get_state", "/internal", "/.env", "/arbitrary.js", "/api/v1/../internal/go/rpc/get_state", "/api/v1/%2e%2e/internal"} {
		response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+resource,
			runtime.Descriptor.FrontendURL, "", "", "{}")
		_ = response.Body.Close()
		if response.StatusCode < 400 {
			t.Fatalf("private path forwarded: %s", resource)
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if len(received) != 4 {
		t.Fatalf("backend calls %d", len(received))
	}
	for _, r := range received {
		if r.Host != runtime.localHost || r.Header.Get("Origin") != runtime.Descriptor.FrontendURL {
			t.Fatal("frontend origin rewritten")
		}
	}
}

func TestDesktopMutatingRPCPreservesSessionCSRFAndNonceOnly(t *testing.T) {
	checked := make(chan bool, 1)
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) {
		content, _ := io.ReadAll(r.Body)
		valid := r.Method == "POST" && r.URL.Path == "/api/v1/rpc/start_autobot" &&
			r.Header.Get("X-Breakout-CSRF") == "public_session_csrf" &&
			r.Header.Get("X-Breakout-Request") == "public_user_command_nonce" &&
			r.Header.Get("Cookie") == "breakout_session=synthetic_owner_session" &&
			string(content) == `{"args":["owner-preview"]}`
		for _, key := range []string{"X-Breakout-Internal", "X-Breakout-Egress", "X-Breakout-Upstream", "Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto"} {
			valid = valid && r.Header.Get(key) == ""
		}
		checked <- valid
		_, _ = io.WriteString(w, `{"ok":true}`)
	})
	r, _ := http.NewRequest("POST", runtime.Descriptor.FrontendURL+"/api/v1/rpc/start_autobot", strings.NewReader(`{"args":["owner-preview"]}`))
	r.Header.Set("Origin", runtime.Descriptor.FrontendURL)
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Cookie", "breakout_session=synthetic_owner_session")
	r.Header.Set("X-Breakout-CSRF", "public_session_csrf")
	r.Header.Set("X-Breakout-Request", "public_user_command_nonce")
	for _, key := range []string{"X-Breakout-Internal", "X-Breakout-Egress", "X-Breakout-Upstream", "Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto"} {
		r.Header.Set(key, "must_not_reach_backend")
	}
	response, err := http.DefaultClient.Do(r)
	if err != nil {
		t.Fatal(err)
	}
	_ = response.Body.Close()
	if response.StatusCode != 200 || !<-checked {
		t.Fatal("desktop owner confirmation boundary changed")
	}
}

func TestMiniSessionOwnerOriginAndRPCAllowlist(t *testing.T) {
	var mu sync.Mutex
	var calls []string
	var nonces []string
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Breakout-Internal") != strings.Repeat("b", 40) {
			t.Error("missing private capability")
		}
		mu.Lock()
		calls = append(calls, r.URL.Path)
		nonces = append(nonces, r.Header.Get("X-Breakout-Request"))
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"ok":true,"result":{"sentinel":true}}`)
	})
	for _, owner := range []int64{0, 322} {
		body, _ := json.Marshal(map[string]string{"init_data": initData(owner)})
		response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/session", runtime.Descriptor.FrontendURL, "", "", string(body))
		_ = response.Body.Close()
		if response.StatusCode != 401 {
			t.Fatal("nonowner authorized")
		}
	}
	token := session(t, runtime)
	for _, origin := range []string{"", "http://evil.invalid", runtime.Descriptor.FrontendURL + "/"} {
		response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/rpc/get_state", origin, token, "", `{"args":[]}`)
		_ = response.Body.Close()
		if response.StatusCode != 403 {
			t.Fatal("invalid origin accepted")
		}
	}
	for _, method := range []string{"get_state", "bootstrap"} {
		response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/rpc/"+method, runtime.Descriptor.FrontendURL, token, "", `{"args":[]}`)
		_ = response.Body.Close()
		if response.StatusCode != 200 {
			t.Fatalf("read failed %d", response.StatusCode)
		}
	}
	for _, method := range []string{"connect_walt", "wallet_settings", "save_settings", "migrate_legacy", "create_controller_pairing", "live_action"} {
		response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/rpc/"+method, runtime.Descriptor.FrontendURL, token, "new_command_nonce_012345", `{"args":[]}`)
		_ = response.Body.Close()
		if response.StatusCode != 403 {
			t.Fatal("private method exposed")
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if len(calls) != 2 || calls[0] != "/internal/go/rpc/get_state" || nonces[0] == nonces[1] || len(nonces[0]) != 48 {
		t.Fatal("internal forwarding boundary invalid")
	}
}

func TestWriteNonceIsSingleUseAndFailedBackendIsNeverRetried(t *testing.T) {
	var mu sync.Mutex
	calls := 0
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) { mu.Lock(); calls++; mu.Unlock(); w.WriteHeader(503) })
	token := session(t, runtime)
	endpoint := runtime.Descriptor.FrontendURL + "/mini/v1/rpc/start_autobot"
	for index, nonce := range []string{"", "short", "owner_request_nonce_012345", "owner_request_nonce_012345"} {
		response := request(t, http.DefaultClient, "POST", endpoint, runtime.Descriptor.FrontendURL, token, nonce, `{"args":["preview"]}`)
		_ = response.Body.Close()
		want := []int{400, 400, 502, 409}[index]
		if response.StatusCode != want {
			t.Fatalf("attempt %d: %d want %d", index, response.StatusCode, want)
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if calls != 1 {
		t.Fatalf("write repeated %d", calls)
	}
}

func TestTelegramControlRevokesSessionAndKeepsLocalURLUnpublished(t *testing.T) {
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) { _, _ = io.WriteString(w, `{"ok":true}`) })
	token := session(t, runtime)
	control := runtime.Descriptor.EgressURL + "/control/telegram"
	body := fmt.Sprintf(`{"token":%q,"owner_id":321,"enabled":true}`, testBot)
	r, _ := http.NewRequest("POST", control, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-Breakout-Egress", strings.Repeat("e", 40))
	response, err := http.DefaultClient.Do(r)
	if err != nil {
		t.Fatal(err)
	}
	content, _ := io.ReadAll(response.Body)
	_ = response.Body.Close()
	if response.StatusCode != 200 || !bytes.Contains(content, []byte(`"miniapp_url":""`)) {
		t.Fatal("local URL advertised to Telegram")
	}
	response = request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/rpc/get_state", runtime.Descriptor.FrontendURL, token, "", `{"args":[]}`)
	_ = response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatal("old session survived credential update")
	}
	for _, mutate := range []func(*http.Request){func(r *http.Request) { r.Header.Del("X-Breakout-Egress") }, func(r *http.Request) { r.Header.Set("Origin", runtime.Descriptor.FrontendURL) }} {
		r, _ = http.NewRequest("POST", control, strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("X-Breakout-Egress", strings.Repeat("e", 40))
		mutate(r)
		response, err = http.DefaultClient.Do(r)
		if err != nil {
			t.Fatal(err)
		}
		_ = response.Body.Close()
		if response.StatusCode != 403 {
			t.Fatal("control capability bypassed")
		}
	}
}

func TestMiniEventsAuthenticateFirstFrameAndAreRevokedByCredentialChange(t *testing.T) {
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"ok":true,"result":{"sentinel":true}}`)
	})
	token := session(t, runtime)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	endpoint := "ws" + strings.TrimPrefix(runtime.Descriptor.FrontendURL, "http") + "/mini/v1/events"
	header := http.Header{"Origin": {runtime.Descriptor.FrontendURL}}
	connection, _, err := websocket.Dial(ctx, endpoint, &websocket.DialOptions{HTTPHeader: header})
	if err != nil {
		t.Fatal(err)
	}
	defer connection.CloseNow()
	if err := connection.Write(ctx, websocket.MessageText, []byte(`{"token":"invalid"}`)); err != nil {
		t.Fatal(err)
	}
	if _, _, err := connection.Read(ctx); websocket.CloseStatus(err) != websocket.StatusPolicyViolation {
		t.Fatal("invalid WS token accepted")
	}
	connection, _, err = websocket.Dial(ctx, endpoint, &websocket.DialOptions{HTTPHeader: header})
	if err != nil {
		t.Fatal(err)
	}
	defer connection.CloseNow()
	message, _ := json.Marshal(map[string]string{"token": token})
	_ = connection.Write(ctx, websocket.MessageText, message)
	_, content, err := connection.Read(ctx)
	if err != nil || !bytes.Contains(content, []byte(`"sentinel":true`)) {
		t.Fatal("authenticated state event unavailable")
	}
	if err := runtime.auth.Update(testBot, 321, true); err != nil {
		t.Fatal(err)
	}
	if _, _, err := connection.Read(ctx); websocket.CloseStatus(err) != websocket.StatusPolicyViolation {
		t.Fatal("revoked WS survived")
	}
	_, response, err := websocket.Dial(ctx, endpoint+"?token="+token, &websocket.DialOptions{HTTPHeader: header})
	if err == nil || response == nil || response.StatusCode != 403 {
		t.Fatal("query token allowed")
	}
}

func TestRuntimeShutdownClosesBothListeners(t *testing.T) {
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(200) })
	runtime.Close(context.Background())
	for _, endpoint := range []string{runtime.Descriptor.FrontendURL, runtime.Descriptor.EgressURL} {
		response, err := (&http.Client{Timeout: time.Second}).Get(endpoint)
		if response != nil {
			_ = response.Body.Close()
		}
		if err == nil {
			t.Fatal("listener survived shutdown")
		}
	}
}

func TestRevocationDuringBackendReadHidesRPCResponse(t *testing.T) {
	entered, release := make(chan struct{}), make(chan struct{})
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) {
		close(entered)
		<-release
		_, _ = io.WriteString(w, `{"ok":true,"result":{"private_new_state":true}}`)
	})
	token := session(t, runtime)
	result := make(chan *http.Response, 1)
	request, _ := http.NewRequest("POST", runtime.Descriptor.FrontendURL+"/mini/v1/rpc/get_state", strings.NewReader(`{"args":[]}`))
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("Origin", runtime.Descriptor.FrontendURL)
	request.Header.Set("Authorization", "Bearer "+token)
	go func() { response, _ := http.DefaultClient.Do(request); result <- response }()
	select {
	case <-entered:
	case <-time.After(3 * time.Second):
		close(release)
		t.Fatal("backend did not start")
	}
	if err := runtime.auth.Update(testBot, 321, true); err != nil {
		close(release)
		t.Fatal(err)
	}
	close(release)
	select {
	case response := <-result:
		if response == nil {
			t.Fatal("response unavailable")
		}
		defer response.Body.Close()
		content, _ := io.ReadAll(response.Body)
		if response.StatusCode != 401 || bytes.Contains(content, []byte("private_new_state")) {
			t.Fatal("revoked RPC exposed backend state")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("revoked RPC did not finish")
	}
}

func TestRevocationDuringBackendReadHidesWebSocketState(t *testing.T) {
	entered, release := make(chan struct{}), make(chan struct{})
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) {
		close(entered)
		<-release
		_, _ = io.WriteString(w, `{"ok":true,"result":{"private_new_state":true}}`)
	})
	token := session(t, runtime)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	connection, _, err := websocket.Dial(ctx, runtime.Descriptor.FrontendURL+"/mini/v1/events", &websocket.DialOptions{HTTPHeader: http.Header{"Origin": {runtime.Descriptor.FrontendURL}}})
	if err != nil {
		close(release)
		t.Fatal(err)
	}
	defer connection.CloseNow()
	message, _ := json.Marshal(map[string]string{"token": token})
	if connection.Write(ctx, websocket.MessageText, message) != nil {
		close(release)
		t.Fatal("WS auth unavailable")
	}
	select {
	case <-entered:
	case <-ctx.Done():
		close(release)
		t.Fatal("backend did not start")
	}
	if err := runtime.auth.Update(testBot, 321, true); err != nil {
		close(release)
		t.Fatal(err)
	}
	close(release)
	_, content, err := connection.Read(ctx)
	if websocket.CloseStatus(err) != websocket.StatusPolicyViolation || len(content) > 0 {
		t.Fatal("revoked WebSocket exposed backend state")
	}
}

func TestEgressOnlyTelegramRegistrationNeverCreatesMiniAppAuthorization(t *testing.T) {
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { t.Error("registration reached backend") }))
	defer backend.Close()
	config := testConfig(backend.URL)
	config.TelegramToken, config.OwnerID = "", 0
	runtime, err := Start(config)
	if err != nil {
		t.Fatal(err)
	}
	defer runtime.Close(context.Background())
	control := func(body string) int {
		request, _ := http.NewRequest("POST", runtime.Descriptor.EgressURL+"/control/telegram-egress", strings.NewReader(body))
		request.Header.Set("Content-Type", "application/json")
		request.Header.Set("X-Breakout-Egress", strings.Repeat("e", 40))
		response, err := http.DefaultClient.Do(request)
		if err != nil {
			t.Fatal(err)
		}
		defer response.Body.Close()
		return response.StatusCode
	}
	if control(fmt.Sprintf(`{"token":%q}`, testBot)) != 200 {
		t.Fatal("legacy token registration failed")
	}
	body, _ := json.Marshal(map[string]string{"init_data": initData(321)})
	response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/session", runtime.Descriptor.FrontendURL, "", "", string(body))
	_ = response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatal("egress credential enabled MiniApp auth")
	}
	if err := runtime.auth.Update(testBot, 321, true); err != nil {
		t.Fatal(err)
	}
	token := session(t, runtime)
	otherBot := "999999:" + strings.Repeat("z", 24)
	if control(fmt.Sprintf(`{"token":%q}`, otherBot)) != 200 {
		t.Fatal("second legacy token registration failed")
	}
	if _, err := runtime.auth.CheckSession(token); err != nil {
		t.Fatal("notification test changed active MiniApp owner/session")
	}
	_ = runtime.auth.Update("", 0, false)
	if control(fmt.Sprintf(`{"token":%q}`, testBot)) != 200 {
		t.Fatal("registration after disable failed")
	}
	if _, err := runtime.auth.CheckSession(token); err == nil {
		t.Fatal("registration restored revoked session")
	}
	for _, body := range []string{
		`{"token":"invalid"}`,
		fmt.Sprintf(`{"token":%q,"owner_id":321,"enabled":true}`, testBot),
		fmt.Sprintf(`{"token":%q,"token":%q}`, testBot, otherBot),
	} {
		if control(body) != 400 {
			t.Fatal("ambiguous registration input accepted")
		}
	}
}

func TestDuplicateMiniRPCAndSessionFieldsNeverReachBackend(t *testing.T) {
	calls := make(chan struct{}, 1)
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) { calls <- struct{}{}; w.WriteHeader(200) })
	token := session(t, runtime)
	for _, body := range []string{`{"args":[],"args":[]}`, `{"args":[{"amount":"1","amount":"2"}]}`} {
		response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/rpc/get_state", runtime.Descriptor.FrontendURL, token, "", body)
		_ = response.Body.Close()
		if response.StatusCode != 400 {
			t.Fatal("duplicate RPC field accepted")
		}
	}
	body := fmt.Sprintf(`{"init_data":%q,"init_data":%q}`, initData(321), initData(321))
	response := request(t, http.DefaultClient, "POST", runtime.Descriptor.FrontendURL+"/mini/v1/session", runtime.Descriptor.FrontendURL, "", "", body)
	_ = response.Body.Close()
	if response.StatusCode != 400 {
		t.Fatal("duplicate init_data accepted")
	}
	select {
	case <-calls:
		t.Fatal("ambiguous input reached backend")
	default:
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	connection, _, err := websocket.Dial(ctx, runtime.Descriptor.FrontendURL+"/mini/v1/events", &websocket.DialOptions{HTTPHeader: http.Header{"Origin": {runtime.Descriptor.FrontendURL}}})
	if err != nil {
		t.Fatal(err)
	}
	defer connection.CloseNow()
	_ = connection.Write(ctx, websocket.MessageText, []byte(fmt.Sprintf(`{"token":%q,"token":%q}`, token, token)))
	if _, _, err := connection.Read(ctx); websocket.CloseStatus(err) != websocket.StatusPolicyViolation {
		t.Fatal("duplicate WS token accepted")
	}
}

func TestRepeatedEarlyDeniedSmallPOSTReturnsJSONWithoutTCPReset(t *testing.T) {
	backendCalls := make(chan struct{}, 1)
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) { backendCalls <- struct{}{}; w.WriteHeader(200) })
	token := session(t, runtime)
	if runtime.auth.Update(testBot, 321, true) != nil {
		t.Fatal("revoke failed")
	}
	for _, test := range []struct {
		path   string
		status int
	}{
		{"/mini/v1/rpc/get_state", 401},
		{"/internal/go/rpc/get_state", 404},
	} {
		for range 20 {
			connection, err := net.DialTimeout("tcp", runtime.localHost, time.Second)
			if err != nil {
				t.Fatal(err)
			}
			_ = connection.SetDeadline(time.Now().Add(3 * time.Second))
			body := `{"args":[]}`
			_, err = fmt.Fprintf(connection, "POST %s HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nAuthorization: Bearer %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s", test.path, runtime.localHost, runtime.Descriptor.FrontendURL, token, len(body), body)
			if err != nil {
				connection.Close()
				t.Fatal(err)
			}
			response, err := http.ReadResponse(bufio.NewReader(connection), nil)
			if err != nil {
				connection.Close()
				t.Fatal("denied POST reset before response")
			}
			content, readErr := io.ReadAll(response.Body)
			_ = response.Body.Close()
			_ = connection.Close()
			if readErr != nil || response.StatusCode != test.status || !bytes.Contains(content, []byte(`"ok":false`)) {
				t.Fatal("denied POST response incomplete")
			}
		}
	}
	select {
	case <-backendCalls:
		t.Fatal("denied POST reached backend")
	default:
	}
}

func TestEmergencyStopKeepsOwnerReplayChecksButDoesNotShareBrowsingBudgets(t *testing.T) {
	backendCalls := make(chan string, 2)
	runtime, _ := startTest(t, func(w http.ResponseWriter, r *http.Request) {
		backendCalls <- r.URL.Path
		_, _ = io.WriteString(w, `{"ok":true,"result":{"stopped":true}}`)
	})
	token := session(t, runtime)
	for index := range 30 {
		if _, err := runtime.auth.AuthorizeWrite(token, fmt.Sprintf("regular_command_%04d", index)); err != nil {
			t.Fatal("could not fill write budget")
		}
	}
	for range 90 {
		if _, err := runtime.auth.Authorize(token); err != nil {
			t.Fatal("could not fill read budget")
		}
	}
	if _, err := runtime.auth.Authorize(token); err == nil {
		t.Fatal("read budget not exhausted")
	}
	if _, err := runtime.auth.AuthorizeWrite(token, "regular_command_after_budget"); err == nil {
		t.Fatal("write budget not exhausted")
	}
	endpoint := runtime.Descriptor.FrontendURL + "/mini/v1/rpc/stop_autobot"
	response := request(t, http.DefaultClient, "POST", endpoint, runtime.Descriptor.FrontendURL, token, "emergency_stop_command_012345", `{"args":[]}`)
	_ = response.Body.Close()
	if response.StatusCode != 200 {
		t.Fatalf("owner stop blocked by browsing: %d", response.StatusCode)
	}
	response = request(t, http.DefaultClient, "POST", endpoint, runtime.Descriptor.FrontendURL, token, "emergency_stop_command_012345", `{"args":[]}`)
	_ = response.Body.Close()
	if response.StatusCode != 409 {
		t.Fatal("emergency stop replay accepted")
	}
	if runtime.auth.Update(testBot, 321, true) != nil {
		t.Fatal("revoke failed")
	}
	response = request(t, http.DefaultClient, "POST", endpoint, runtime.Descriptor.FrontendURL, token, "another_emergency_command_012345", `{"args":[]}`)
	_ = response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatal("revoked owner could stop")
	}
	if len(backendCalls) != 1 || <-backendCalls != "/internal/go/rpc/stop_autobot" {
		t.Fatal("extra mutation bypassed regular admission")
	}
}
