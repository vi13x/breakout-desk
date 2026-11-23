package egress

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"
)

const capability = "private_egress_capability_0123456789abcdef"
const bot = "123456:abcdefghijklmnopqrstuvwxyzABCDE"

type roundTripper func(*http.Request) (*http.Response, error)

func (f roundTripper) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func fixture() *Handler { return New(capability, bot) }

func authorized(method, upstream, body string) *http.Request {
	r := httptest.NewRequest(method, "/v1/http", strings.NewReader(body))
	r.RemoteAddr = "127.0.0.1:1234"
	r.Header.Set("X-Breakout-Egress", capability)
	r.Header.Set("X-Breakout-Upstream", upstream)
	r.Header.Set("Content-Type", "application/json")
	return r
}

func TestExternalHTTPAllowlistHasExactHostPathMethodAndConfiguredBot(t *testing.T) {
	h := fixture()
	for _, test := range []struct {
		method, target string
		allowed        bool
	}{
		{"POST", "https://api.hyperliquid.xyz/info", true},
		{"GET", "https://api.hyperliquid.xyz/info", false},
		{"POST", "https://api.hyperliquid.xyz/exchange", false},
		{"POST", "https://api.hyperliquid.xyz/info?secret=x", false},
		{"POST", "https://walletbot.me/bot-relay/public-api/mcp", true},
		{"GET", "https://walletbot.me/.well-known/oauth-authorization-server", true},
		{"DELETE", "https://walletbot.me/bot-relay/public-api/mcp", true},
		{"PUT", "https://walletbot.me/bot-relay/public-api/mcp", false},
		{"GET", "http://walletbot.me/", false},
		{"GET", "https://walletbot.me:444/", false},
		{"GET", "https://user:credential@walletbot.me/", false},
		{"GET", "https://walletbot.me.evil.invalid/", false},
		{"GET", "https://127.0.0.1/", false},
		{"GET", "https://localhost/", false},
		{"GET", "https://walletbot.me/%2e%2e/private", false},
		{"GET", "https://walletbot.me/\r\nX-Secret: value", false},
		{"POST", "https://api.telegram.org/bot" + bot + "/sendMessage", true},
		{"POST", "https://api.telegram.org/bot" + bot + "/getUpdates", true},
		{"POST", "https://api.telegram.org/bot" + bot + "/getWebhookInfo", true},
		{"POST", "https://api.telegram.org/bot" + bot + "/setChatMenuButton", true},
		{"POST", "https://api.telegram.org/botother:abcdefghijklmnopqrstuvwxyzABCDE/sendMessage", false},
		{"POST", "https://api.telegram.org/bot" + bot + "/setWebhook", false},
		{"POST", "https://api.telegram.org/bot" + bot + "/deleteWebhook", false},
		{"GET", "https://api.telegram.org/bot" + bot + "/getMe", false},
	} {
		_, allowed := h.allowed(test.method, test.target)
		if allowed != test.allowed {
			t.Errorf("allowlist mismatch %s %s", test.method, test.target)
		}
	}
	h.ClearTelegram()
	if _, allowed := h.allowed("POST", "https://api.telegram.org/bot"+bot+"/getMe"); allowed {
		t.Fatal("disabled bot remained eligible")
	}
}

func TestTelegramPollingStartupPassesEgressWithoutGrantingWebhookMutations(t *testing.T) {
	h := New(capability, "")
	if h.RegisterTelegram(bot) != nil {
		t.Fatal("inert token registration failed")
	}
	var received []string
	h.client.Transport = roundTripper(func(r *http.Request) (*http.Response, error) {
		method := strings.TrimPrefix(r.URL.Path, "/bot"+bot+"/")
		received = append(received, method)
		if r.Method != "POST" || r.URL.Host != "api.telegram.org" || r.Header.Get("X-Breakout-Egress") != "" {
			t.Error("Telegram transport boundary changed")
		}
		result := `{}`
		switch method {
		case "getMe":
			result = `{"id":123456,"is_bot":true,"username":"inert_test_bot"}`
		case "getWebhookInfo":
			result = `{"url":"","pending_update_count":0}`
		case "getUpdates":
			result = `[]`
		}
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(`{"ok":true,"result":` + result + `}`))}, nil
	})
	wanted := []string{"getMe", "getWebhookInfo", "setMyCommands", "sendMessage", "getUpdates"}
	for _, method := range wanted {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, authorized("POST", "https://api.telegram.org/bot"+bot+"/"+method, `{}`))
		if w.Code != 200 {
			t.Fatalf("polling startup blocked at %s: %d", method, w.Code)
		}
	}
	if strings.Join(received, ",") != strings.Join(wanted, ",") {
		t.Fatal("startup request was dropped or duplicated")
	}
	for _, method := range []string{"setWebhook", "deleteWebhook"} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, authorized("POST", "https://api.telegram.org/bot"+bot+"/"+method, `{}`))
		if w.Code != 403 || len(received) != len(wanted) {
			t.Fatal("webhook modification permission widened")
		}
	}
}

func TestRegisteredTelegramTokensAreExactBoundedAndIndependent(t *testing.T) {
	h := New(capability, "")
	first := "100:" + strings.Repeat("a", 24)
	second := "200:" + strings.Repeat("b", 24)
	for _, token := range []string{first, second} {
		if err := h.RegisterTelegram(token); err != nil {
			t.Fatal(err)
		}
	}
	for _, token := range []string{first, second} {
		if _, allowed := h.allowed("POST", "https://api.telegram.org/bot"+token+"/getMe"); !allowed {
			t.Fatal("owned bot denied")
		}
	}
	if _, allowed := h.allowed("POST", "https://api.telegram.org/bot300:"+strings.Repeat("c", 24)+"/getMe"); allowed {
		t.Fatal("unregistered bot allowed")
	}
	for _, token := range []string{"", "not-a-token", "123:short", "123:abcdefghijklmnopqrst/extra", "123:abcdefghijklmnopqrst\n"} {
		if h.RegisterTelegram(token) == nil {
			t.Fatal("invalid bot credential registered")
		}
	}
	if len(h.telegram) != 2 {
		t.Fatal("invalid credential mutated registry")
	}
	for index := range 12 {
		if err := h.RegisterTelegram(fmt.Sprintf("%d:%s", index+1000, strings.Repeat("x", 24))); err != nil {
			t.Fatal(err)
		}
	}
	if len(h.telegram) != MaxTelegramTokens {
		t.Fatal("unbounded token registry")
	}
	if _, allowed := h.allowed("POST", "https://api.telegram.org/bot"+first+"/getMe"); allowed {
		t.Fatal("LRU did not evict old test credential")
	}
	h.ClearTelegram()
	if len(h.telegram) != 0 {
		t.Fatal("credentials retained after shutdown")
	}
}

func TestDNSPublicIPGuardRejectsLocalReservedAndMappedAddresses(t *testing.T) {
	for _, raw := range []string{"127.0.0.1", "10.0.0.1", "192.168.1.1", "172.16.1.1", "169.254.169.254", "0.0.0.0", "100.64.0.1", "192.0.2.1", "198.18.0.1", "224.0.0.1", "255.255.255.255", "::1", "fc00::1", "fe80::1", "ff02::1", "::ffff:127.0.0.1", "2001:db8::1", "64:ff9b::7f00:1"} {
		if PublicIP(netip.MustParseAddr(raw)) {
			t.Errorf("unsafe IP accepted: %s", raw)
		}
	}
	for _, raw := range []string{"1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"} {
		if !PublicIP(netip.MustParseAddr(raw)) {
			t.Errorf("public IP rejected: %s", raw)
		}
	}
}

func TestEgressRequiresLoopbackCapabilityAndAbsenceOfOrigin(t *testing.T) {
	h := fixture()
	var calls atomic.Int32
	h.client.Transport = roundTripper(func(r *http.Request) (*http.Response, error) {
		calls.Add(1)
		return nil, errors.New("must not be called")
	})
	for _, mutate := range []func(*http.Request){
		func(r *http.Request) { r.RemoteAddr = "192.0.2.1:1234" },
		func(r *http.Request) { r.Header.Del("X-Breakout-Egress") },
		func(r *http.Request) { r.Header.Set("X-Breakout-Egress", "incorrect") },
		func(r *http.Request) { r.Header.Add("X-Breakout-Egress", capability) },
		func(r *http.Request) { r.Header.Set("Origin", "http://127.0.0.1") },
		func(r *http.Request) { r.Header["Origin"] = []string{""} },
		func(r *http.Request) { r.Header["Origin"] = []string{"", "http://evil.invalid"} },
	} {
		r := authorized("POST", "https://api.hyperliquid.xyz/info", "{}")
		mutate(r)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != 403 {
			t.Fatalf("invalid capability accepted: %d", w.Code)
		}
	}
	if calls.Load() != 0 {
		t.Fatal("unauthenticated request reached transport")
	}
}

func TestHTTPPreservesBodyAndStripsCapabilitiesAndReplayHeaders(t *testing.T) {
	h := fixture()
	calls := 0
	h.client.Transport = roundTripper(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.String() != "https://walletbot.me/bot-relay/public-api/mcp" || r.Method != "POST" {
			t.Error("upstream changed")
		}
		content, _ := io.ReadAll(r.Body)
		if string(content) != `{"opaque":"body"}` {
			t.Error("body changed")
		}
		if r.Header.Get("Authorization") != "Bearer synthetic-upstream-oauth" || r.GetBody != nil {
			t.Error("OAuth lost or POST became replayable")
		}
		for _, key := range []string{"X-Breakout-Egress", "X-Breakout-Upstream", "Idempotency-Key", "X-Idempotency-Key", "Cookie", "Connection", "X-Remove", "Forwarded"} {
			if r.Header.Get(key) != "" {
				t.Errorf("private/hop header forwarded: %s", key)
			}
		}
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"application/json"}, "Set-Cookie": {"secret=hidden"}}, Body: io.NopCloser(strings.NewReader(`{"ok":true}`))}, nil
	})
	r := authorized("POST", "https://walletbot.me/bot-relay/public-api/mcp", `{"opaque":"body"}`)
	r.Header.Set("Authorization", "Bearer synthetic-upstream-oauth")
	for _, key := range []string{"Idempotency-Key", "X-Idempotency-Key", "Cookie", "X-Remove", "Forwarded"} {
		r.Header.Set(key, "remove")
	}
	r.Header.Set("Connection", "X-Remove")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 200 || w.Body.String() != `{"ok":true}` || w.Header().Get("Set-Cookie") != "" || calls != 1 {
		t.Fatal("HTTP proxy boundary mismatch")
	}
}

func TestHTTPTransportFailureAndRedirectDoNotReplayPost(t *testing.T) {
	for _, redirect := range []bool{false, true} {
		h := fixture()
		calls := 0
		h.client.Transport = roundTripper(func(r *http.Request) (*http.Response, error) {
			calls++
			if !redirect {
				return nil, errors.New("credential-bearing diagnostic must remain private")
			}
			return &http.Response{StatusCode: 307, Header: http.Header{"Location": {"https://walletbot.me/other"}}, Body: io.NopCloser(strings.NewReader("private"))}, nil
		})
		w := httptest.NewRecorder()
		h.ServeHTTP(w, authorized("POST", "https://walletbot.me/operation", "{}"))
		if w.Code != 502 || calls != 1 || strings.Contains(w.Body.String(), "credential") || w.Header().Get("Location") != "" {
			t.Fatal("error replay or credential disclosure")
		}
	}
}

func TestOversizeRequestAndResponseAreBounded(t *testing.T) {
	h := fixture()
	calls := 0
	h.client.Transport = roundTripper(func(r *http.Request) (*http.Response, error) {
		calls++
		return &http.Response{StatusCode: 200, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(strings.Repeat("x", MaxBody+1)))}, nil
	})
	w := httptest.NewRecorder()
	h.ServeHTTP(w, authorized("POST", "https://api.hyperliquid.xyz/info", strings.Repeat("x", MaxBody+1)))
	if w.Code != 413 || calls != 0 {
		t.Fatal("oversize request escaped bound")
	}
	w = httptest.NewRecorder()
	h.ServeHTTP(w, authorized("POST", "https://api.hyperliquid.xyz/info", "{}"))
	if w.Code != 502 || w.Body.Len() > 1024 {
		t.Fatal("oversize response escaped bound")
	}
}

func TestSSEResponseFlushesBeforeUpstreamCompletes(t *testing.T) {
	h := fixture()
	release := make(chan struct{})
	h.client.Transport = roundTripper(func(r *http.Request) (*http.Response, error) {
		reader, writer := io.Pipe()
		go func() {
			defer writer.Close()
			_, _ = io.WriteString(writer, "data: first\n\n")
			select {
			case <-release:
			case <-r.Context().Done():
			}
		}()
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: reader}, nil
	})
	server := httptest.NewServer(h)
	defer server.Close()
	defer close(release)
	r, _ := http.NewRequest("POST", server.URL+"/v1/http", strings.NewReader("{}"))
	r.Header.Set("X-Breakout-Egress", capability)
	r.Header.Set("X-Breakout-Upstream", "https://walletbot.me/events")
	response, err := (&http.Client{Timeout: 3 * time.Second}).Do(r)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	line, err := bufio.NewReader(response.Body).ReadString('\n')
	if err != nil || line != "data: first\n" {
		t.Fatal("SSE buffered until completion")
	}
}

func TestWebSocketRelayBackpressureAndCancellation(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		connection, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer connection.CloseNow()
		for {
			kind, content, err := connection.Read(r.Context())
			if err != nil {
				return
			}
			if connection.Write(r.Context(), kind, content) != nil {
				return
			}
		}
	}))
	defer upstream.Close()
	finished := make(chan struct{})
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		remote, _, err := websocket.Dial(r.Context(), upstream.URL, nil)
		if err != nil {
			t.Error("inert upstream unavailable")
			return
		}
		local, err := websocket.Accept(w, r, nil)
		if err != nil {
			remote.CloseNow()
			return
		}
		ctx, cancel := context.WithCancel(r.Context())
		Relay(ctx, cancel, local, remote)
		close(finished)
	}))
	defer proxy.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	connection, _, err := websocket.Dial(ctx, proxy.URL, nil)
	if err != nil {
		t.Fatal(err)
	}
	for index := range 20 {
		message := strings.Repeat("a", index+1)
		if err := connection.Write(ctx, websocket.MessageText, []byte(message)); err != nil {
			t.Fatal(err)
		}
		_, actual, err := connection.Read(ctx)
		if err != nil || string(actual) != message {
			t.Fatal("relay dropped or changed a message")
		}
	}
	_ = connection.CloseNow()
	select {
	case <-finished:
	case <-time.After(2 * time.Second):
		t.Fatal("relay outlived cancellation")
	}
}
