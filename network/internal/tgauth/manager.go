package tgauth

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"net"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	SessionTTL     = 6 * time.Hour
	MaxSessions    = 8
	MaxWriteNonces = 4096
	MaxStopNonces  = 256
)

var (
	ErrSession    = errors.New("Mini App session is unavailable or expired")
	ErrRateLimit  = errors.New("Mini App request limit reached")
	ErrReplay     = errors.New("Mini App command has already been used")
	botCredential = regexp.MustCompile(`^[0-9]{1,20}:[A-Za-z0-9_-]{20,200}$`)
	noncePattern  = regexp.MustCompile(`^[A-Za-z0-9_-]{16,80}$`)
)

type Session struct {
	Token       string `json:"token"`
	ExpiresAtMS int64  `json:"expires_at_ms"`
	OwnerID     int64  `json:"owner_id"`
}

type Principal struct {
	OwnerID int64 `json:"owner_id"`
}

type sessionRecord struct {
	owner      int64
	created    time.Time
	expires    time.Time
	reads      []time.Time
	writes     []time.Time
	nonces     map[[sha256.Size]byte]struct{}
	stops      []time.Time
	stopNonces map[[sha256.Size]byte]struct{}
}

// Manager retains only hashes of opaque session tokens, entirely in memory.
type Manager struct {
	mu       sync.Mutex
	botToken string
	owner    int64
	enabled  bool
	origin   string
	clock    func() time.Time
	sessions map[[sha256.Size]byte]*sessionRecord
	logins   []time.Time
}

func New(botToken string, ownerID int64, publicOrigin string) (*Manager, error) {
	return NewWithClock(botToken, ownerID, publicOrigin, time.Now)
}

func NewWithClock(botToken string, ownerID int64, publicOrigin string, clock func() time.Time) (*Manager, error) {
	if clock == nil {
		return nil, ErrCredentials
	}
	origin, err := validateOrigin(publicOrigin)
	if err != nil {
		return nil, err
	}
	m := &Manager{origin: origin, clock: clock, sessions: make(map[[sha256.Size]byte]*sessionRecord)}
	if err := m.Update(botToken, ownerID, botToken != "" || ownerID != 0); err != nil {
		return nil, err
	}
	return m, nil
}

func validateOrigin(raw string) (string, error) {
	if raw == "" {
		return "", nil
	}
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Host == "" || parsed.User != nil || parsed.RawQuery != "" ||
		parsed.Fragment != "" || (parsed.Path != "" && parsed.Path != "/") ||
		strings.ContainsAny(raw, "\x00\r\n\\ ") {
		return "", ErrCredentials
	}
	loopback := parsed.Hostname() == "localhost"
	if ip := net.ParseIP(parsed.Hostname()); ip != nil {
		loopback = ip.IsLoopback()
	}
	if parsed.Scheme != "https" && !(parsed.Scheme == "http" && loopback) {
		return "", ErrCredentials
	}
	if port := parsed.Port(); port != "" {
		number, err := strconv.Atoi(port)
		if err != nil || number < 1 || number > 65535 {
			return "", ErrCredentials
		}
	}
	return strings.TrimSuffix(strings.ToLower(raw), "/"), nil
}

func (m *Manager) PublicOrigin() string { return m.origin }

// Update revokes every prior session, including a refresh with the same credentials.
func (m *Manager) Update(botToken string, ownerID int64, enabled bool) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.sessions = make(map[[sha256.Size]byte]*sessionRecord)
	m.logins = nil
	m.botToken, m.owner, m.enabled = "", 0, false
	if !enabled {
		return nil
	}
	if !botCredential.MatchString(botToken) || ownerID <= 0 || ownerID > maxOwnerID {
		return ErrCredentials
	}
	m.botToken, m.owner, m.enabled = botToken, ownerID, true
	return nil
}

func (m *Manager) prune(now time.Time) {
	for key, record := range m.sessions {
		if !now.Before(record.expires) || now.Before(record.created) {
			delete(m.sessions, key)
		}
	}
}

func recent(items []time.Time, now time.Time) []time.Time {
	first := 0
	for first < len(items) && !items[first].After(now.Add(-time.Minute)) {
		first++
	}
	return items[first:]
}

func (m *Manager) CreateSession(initData string) (Session, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if !m.enabled {
		return Session{}, ErrCredentials
	}
	now := m.clock()
	m.prune(now)
	m.logins = recent(m.logins, now)
	if len(m.logins) >= 30 {
		return Session{}, ErrRateLimit
	}
	m.logins = append(m.logins, now)
	user, err := ValidateInitData(initData, m.botToken, m.owner, now)
	if err != nil {
		return Session{}, err
	}
	if len(m.sessions) >= MaxSessions {
		return Session{}, ErrRateLimit
	}
	var random [32]byte
	if _, err := rand.Read(random[:]); err != nil {
		return Session{}, ErrSession
	}
	token := base64.RawURLEncoding.EncodeToString(random[:])
	expires := now.Add(SessionTTL)
	m.sessions[sha256.Sum256([]byte(token))] = &sessionRecord{
		owner: user.ID, created: now, expires: expires, nonces: make(map[[sha256.Size]byte]struct{}),
		stopNonces: make(map[[sha256.Size]byte]struct{}),
	}
	return Session{Token: token, ExpiresAtMS: expires.UnixMilli(), OwnerID: user.ID}, nil
}

func (m *Manager) checkSessionLocked(token string, now time.Time) (*sessionRecord, error) {
	if !m.enabled || len(token) != 43 {
		return nil, ErrSession
	}
	m.prune(now)
	record := m.sessions[sha256.Sum256([]byte(token))]
	if record == nil {
		return nil, ErrSession
	}
	return record, nil
}

func (m *Manager) authorizeLocked(token string, now time.Time) (*sessionRecord, error) {
	record, err := m.checkSessionLocked(token, now)
	if err != nil {
		return nil, err
	}
	record.reads = recent(record.reads, now)
	if len(record.reads) >= 120 {
		return nil, ErrRateLimit
	}
	record.reads = append(record.reads, now)
	return record, nil
}

// CheckSession revalidates an already admitted operation after I/O without
// charging its read budget a second time. Update immediately invalidates it.
func (m *Manager) CheckSession(token string) (Principal, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	record, err := m.checkSessionLocked(token, m.clock())
	if err != nil {
		return Principal{}, err
	}
	return Principal{OwnerID: record.owner}, nil
}

func (m *Manager) Authorize(token string) (Principal, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	record, err := m.authorizeLocked(token, m.clock())
	if err != nil {
		return Principal{}, err
	}
	return Principal{OwnerID: record.owner}, nil
}

func (m *Manager) AuthorizeWrite(token, nonce string) (Principal, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if !noncePattern.MatchString(nonce) {
		return Principal{}, ErrReplay
	}
	now := m.clock()
	record, err := m.authorizeLocked(token, now)
	if err != nil {
		return Principal{}, err
	}
	digest := sha256.Sum256([]byte(nonce))
	if _, duplicate := record.nonces[digest]; duplicate {
		return Principal{}, ErrReplay
	}
	if _, duplicate := record.stopNonces[digest]; duplicate {
		return Principal{}, ErrReplay
	}
	record.writes = recent(record.writes, now)
	if len(record.writes) >= 30 || len(record.nonces) >= MaxWriteNonces {
		return Principal{}, ErrRateLimit
	}
	// Retain nonces for the entire session lifetime; never make an old command
	// reusable when a sliding rate window expires. A full map fails closed.
	record.nonces[digest] = struct{}{}
	record.writes = append(record.writes, now)
	return Principal{OwnerID: record.owner}, nil
}

// AuthorizeStop preserves a bounded emergency path when ordinary polling or
// commands exhaust their quotas. Ownership, expiry and replay checks still apply.
func (m *Manager) AuthorizeStop(token, nonce string) (Principal, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if !noncePattern.MatchString(nonce) {
		return Principal{}, ErrReplay
	}
	now := m.clock()
	record, err := m.checkSessionLocked(token, now)
	if err != nil {
		return Principal{}, err
	}
	digest := sha256.Sum256([]byte(nonce))
	if _, duplicate := record.nonces[digest]; duplicate {
		return Principal{}, ErrReplay
	}
	if _, duplicate := record.stopNonces[digest]; duplicate {
		return Principal{}, ErrReplay
	}
	record.stops = recent(record.stops, now)
	if len(record.stops) >= 16 || len(record.stopNonces) >= MaxStopNonces {
		return Principal{}, ErrRateLimit
	}
	record.stopNonces[digest] = struct{}{}
	record.stops = append(record.stops, now)
	return Principal{OwnerID: record.owner}, nil
}
