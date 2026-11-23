package tgauth

import (
	"crypto/sha256"
	"fmt"
	"sync"
	"testing"
	"time"
)

func testManager(t *testing.T) (*Manager, *time.Time) {
	t.Helper()
	now := time.Unix(1800000000, 0)
	m, err := NewWithClock(testBotToken, testOwner, "https://mini.example", func() time.Time { return now })
	if err != nil {
		t.Fatal(err)
	}
	return m, &now
}

func login(t *testing.T, m *Manager, now time.Time) Session {
	t.Helper()
	s, err := m.CreateSession(signed(fieldsAt(now)))
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func TestOpaqueSessionsAreHashedBoundedAndExpireAfterSixHours(t *testing.T) {
	m, now := testManager(t)
	var sessions []Session
	for i := 0; i < MaxSessions; i++ {
		s := login(t, m, *now)
		if len(s.Token) != 43 || s.ExpiresAtMS != now.Add(SessionTTL).UnixMilli() || s.OwnerID != testOwner {
			t.Fatal("invalid session shape")
		}
		if m.sessions[sha256.Sum256([]byte(s.Token))] == nil {
			t.Fatal("session not indexed by its hash")
		}
		for _, prior := range sessions {
			if prior.Token == s.Token {
				t.Fatal("session token reused")
			}
		}
		sessions = append(sessions, s)
	}
	if _, err := m.CreateSession(signed(fieldsAt(*now))); err == nil {
		t.Fatal("unbounded sessions")
	}
	for _, s := range sessions {
		if _, err := m.Authorize(s.Token); err != nil {
			t.Fatal("capacity check evicted a valid session")
		}
	}
	*now = now.Add(SessionTTL)
	for _, s := range sessions {
		if _, err := m.Authorize(s.Token); err == nil {
			t.Fatal("expired session accepted")
		}
	}
	if len(m.sessions) != 0 {
		t.Fatal("expired sessions not pruned")
	}
	login(t, m, *now)
}

func TestCredentialUpdatesDisableAndInvalidConfigurationRevokeEverySession(t *testing.T) {
	for _, mode := range []string{"same", "disabled", "invalid", "another_owner"} {
		t.Run(mode, func(t *testing.T) {
			m, now := testManager(t)
			s := login(t, m, *now)
			var err error
			switch mode {
			case "same":
				err = m.Update(testBotToken, testOwner, true)
			case "disabled":
				err = m.Update("", 0, false)
			case "invalid":
				err = m.Update("bad", testOwner, true)
			case "another_owner":
				err = m.Update(testBotToken, testOwner+1, true)
			}
			if (err != nil) != (mode == "invalid") {
				t.Fatalf("unexpected configure outcome: %v", err)
			}
			if _, err := m.Authorize(s.Token); err == nil {
				t.Fatal("configuration failed to revoke session")
			}
			if len(m.sessions) != 0 {
				t.Fatal("sessions retained after configure")
			}
			if mode == "disabled" || mode == "invalid" {
				if m.botToken != "" || m.owner != 0 {
					t.Fatal("disabled credentials retained")
				}
				if _, err := m.CreateSession(signed(fieldsAt(*now))); err == nil {
					t.Fatal("disabled login accepted")
				}
			}
		})
	}
}

func TestWriteNonceIsOneUseForTheEntireSessionNotJustTheRateWindow(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	const nonce = "one-use-request-0123456789"
	if p, err := m.AuthorizeWrite(s.Token, nonce); err != nil || p.OwnerID != testOwner {
		t.Fatal(err)
	}
	if _, err := m.AuthorizeWrite(s.Token, nonce); err != ErrReplay {
		t.Fatalf("replay accepted: %v", err)
	}
	*now = now.Add(2 * time.Minute)
	if _, err := m.AuthorizeWrite(s.Token, nonce); err != ErrReplay {
		t.Fatalf("old nonce became reusable: %v", err)
	}
	for _, bad := range []string{"", "short", "invalid-nonce-contains spaces", "https://host/nonce-0123456789"} {
		if _, err := m.AuthorizeWrite(s.Token, bad); err == nil {
			t.Fatal("malformed nonce accepted")
		}
	}
}

func TestConcurrentDuplicateWriteOnlyOneCallerIsAuthorized(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	var wg sync.WaitGroup
	var mu sync.Mutex
	accepted := 0
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := m.AuthorizeWrite(s.Token, "concurrent-request-0123456789"); err == nil {
				mu.Lock()
				accepted++
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	if accepted != 1 {
		t.Fatalf("duplicate writes authorized %d times", accepted)
	}
}

func TestReadWriteAndLoginRatesAreBoundedAndRecoverAfterTheirWindow(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	for i := 0; i < 120; i++ {
		if _, err := m.Authorize(s.Token); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := m.Authorize(s.Token); err != ErrRateLimit {
		t.Fatal("read limit not enforced")
	}
	*now = now.Add(time.Minute)
	for i := 0; i < 30; i++ {
		if _, err := m.AuthorizeWrite(s.Token, fmt.Sprintf("write-request-%020d", i)); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := m.AuthorizeWrite(s.Token, "another-request-0123456789"); err != ErrRateLimit {
		t.Fatal("write rate not enforced")
	}
	*now = now.Add(time.Minute)
	if _, err := m.AuthorizeWrite(s.Token, "another-request-0123456789"); err != nil {
		t.Fatal("write rate did not recover")
	}
	for i := 0; i < 30; i++ {
		_, _ = m.CreateSession("forged")
	}
	if _, err := m.CreateSession(signed(fieldsAt(*now))); err != ErrRateLimit {
		t.Fatal("login attempt rate not enforced")
	}
	*now = now.Add(time.Minute)
	login(t, m, *now)
}

func TestNonceMemoryHasAHardCapAndDoesNotEvictReplayEvidence(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	for i := 0; i < MaxWriteNonces; i++ {
		if i%30 == 0 {
			*now = now.Add(time.Minute)
		}
		if _, err := m.AuthorizeWrite(s.Token, fmt.Sprintf("nonce-request-%020d", i)); err != nil {
			t.Fatal(err)
		}
	}
	*now = now.Add(time.Minute)
	if _, err := m.AuthorizeWrite(s.Token, "one-more-nonce-0123456789"); err != ErrRateLimit {
		t.Fatal("nonce cap not enforced")
	}
	if _, err := m.AuthorizeWrite(s.Token, fmt.Sprintf("nonce-request-%020d", 0)); err != ErrReplay {
		t.Fatal("old nonce was evicted")
	}
}

func TestManagerRejectsUnsafeOriginsAndBeginsDisabledWithoutCredentials(t *testing.T) {
	for _, origin := range []string{"http://remote.example", "https://u:p@mini.example", "https://mini.example/path", "https://mini.example?secret=x", "https://mini.example:99999"} {
		if _, err := New("", 0, origin); err == nil {
			t.Fatal("unsafe origin accepted")
		}
	}
	m, err := New("", 0, "http://127.0.0.1:8765")
	if err != nil {
		t.Fatal(err)
	}
	if m.PublicOrigin() != "http://127.0.0.1:8765" {
		t.Fatal("origin mismatch")
	}
	if _, err := m.CreateSession("anything"); err == nil {
		t.Fatal("unconfigured Mini App accepted")
	}
}

func TestPostIORevalidationDoesNotSpendTheReadRequestBudget(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	for i := 0; i < 500; i++ {
		if principal, err := m.CheckSession(s.Token); err != nil || principal.OwnerID != testOwner {
			t.Fatal("valid session rejected during revalidation")
		}
	}
	for i := 0; i < 120; i++ {
		if _, err := m.Authorize(s.Token); err != nil {
			t.Fatal("post-I/O checks consumed the request quota")
		}
	}
	if _, err := m.Authorize(s.Token); err != ErrRateLimit {
		t.Fatal("ordinary authorization no longer enforces rate limits")
	}
	if _, err := m.CheckSession(s.Token); err != nil {
		t.Fatal("revalidation incorrectly enforces a second rate charge")
	}
}

func TestPostIORevalidationRejectsRevokedAndExpiredSessions(t *testing.T) {
	for _, change := range []string{"reconfigured", "disabled", "expired"} {
		t.Run(change, func(t *testing.T) {
			m, now := testManager(t)
			s := login(t, m, *now)
			switch change {
			case "reconfigured":
				if err := m.Update(testBotToken, testOwner, true); err != nil {
					t.Fatal(err)
				}
			case "disabled":
				if err := m.Update("", 0, false); err != nil {
					t.Fatal(err)
				}
			case "expired":
				*now = now.Add(SessionTTL)
			}
			if _, err := m.CheckSession(s.Token); err == nil {
				t.Fatal("post-I/O check accepted an invalidated session")
			}
		})
	}
}

func TestEmergencyStopRemainsAvailableAfterReadAndWriteQuotasAreExhausted(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	for i := 0; i < 30; i++ {
		if _, err := m.AuthorizeWrite(s.Token, fmt.Sprintf("ordinary-write-%020d", i)); err != nil {
			t.Fatal(err)
		}
	}
	for i := 0; i < 90; i++ {
		if _, err := m.Authorize(s.Token); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := m.Authorize(s.Token); err != ErrRateLimit {
		t.Fatal("read limit did not fill")
	}
	if _, err := m.AuthorizeWrite(s.Token, "over-limit-write-0123456789"); err != ErrRateLimit {
		t.Fatal("ordinary write unexpectedly admitted")
	}
	const stopNonce = "emergency-stop-0123456789"
	if principal, err := m.AuthorizeStop(s.Token, stopNonce); err != nil || principal.OwnerID != testOwner {
		t.Fatalf("exhausted ordinary quotas blocked stop: %v", err)
	}
	if _, err := m.AuthorizeStop(s.Token, stopNonce); err != ErrReplay {
		t.Fatal("duplicate stop accepted")
	}
	if err := m.Update("", 0, false); err != nil {
		t.Fatal(err)
	}
	if _, err := m.AuthorizeStop(s.Token, "revoked-emergency-0123456789"); err != ErrSession {
		t.Fatal("revoked owner could stop")
	}
}

func TestEmergencyAndOrdinaryCommandsShareOneUseNonceEvidence(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	const ordinary = "ordinary-request-0123456789"
	const emergency = "emergency-request-0123456789"
	if _, err := m.AuthorizeWrite(s.Token, ordinary); err != nil {
		t.Fatal(err)
	}
	if _, err := m.AuthorizeStop(s.Token, ordinary); err != ErrReplay {
		t.Fatal("ordinary nonce replayed through emergency path")
	}
	if _, err := m.AuthorizeStop(s.Token, emergency); err != nil {
		t.Fatal(err)
	}
	if _, err := m.AuthorizeWrite(s.Token, emergency); err != ErrReplay {
		t.Fatal("emergency nonce replayed through ordinary path")
	}
	*now = now.Add(2 * time.Minute)
	if _, err := m.AuthorizeStop(s.Token, emergency); err != ErrReplay {
		t.Fatal("stop nonce became reusable after rate reset")
	}
	*now = now.Add(SessionTTL)
	if _, err := m.AuthorizeStop(s.Token, "expired-emergency-0123456789"); err != ErrSession {
		t.Fatal("expired stop session accepted")
	}
}

func TestEmergencyStopBurstAndNonceMemoryHaveDedicatedHardBounds(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	for i := 0; i < MaxStopNonces; i++ {
		if i > 0 && i%16 == 0 {
			if _, err := m.AuthorizeStop(s.Token, fmt.Sprintf("stop-request-%020d", i)); err != ErrRateLimit {
				t.Fatal("stop burst limit missing")
			}
			*now = now.Add(time.Minute)
		}
		if _, err := m.AuthorizeStop(s.Token, fmt.Sprintf("stop-request-%020d", i)); err != nil {
			t.Fatal(err)
		}
	}
	*now = now.Add(time.Minute)
	if _, err := m.AuthorizeStop(s.Token, "full-stop-memory-0123456789"); err != ErrRateLimit {
		t.Fatal("stop nonce memory is unbounded")
	}
	if _, err := m.AuthorizeStop(s.Token, fmt.Sprintf("stop-request-%020d", 0)); err != ErrReplay {
		t.Fatal("old stop replay evidence was evicted")
	}
	if _, err := m.AuthorizeWrite(s.Token, "ordinary-after-stops-0123456789"); err != nil {
		t.Fatal("emergency quota consumed ordinary quota")
	}
}

func TestFullOrdinaryNonceStoreDoesNotConsumeReservedEmergencyCapacity(t *testing.T) {
	m, now := testManager(t)
	s := login(t, m, *now)
	for i := 0; i < MaxWriteNonces; i++ {
		if i%30 == 0 {
			*now = now.Add(time.Minute)
		}
		if _, err := m.AuthorizeWrite(s.Token, fmt.Sprintf("normal-capacity-%020d", i)); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := m.AuthorizeStop(s.Token, "reserved-emergency-capacity-0123456789"); err != nil {
		t.Fatal("normal nonce store blocked emergency stop")
	}
	if _, err := m.AuthorizeStop(s.Token, fmt.Sprintf("normal-capacity-%020d", 0)); err != ErrReplay {
		t.Fatal("full ordinary store allowed nonce replay through stop")
	}
}
