// Package tgauth authenticates the owner's Telegram Mini App data on the server.
package tgauth

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

var (
	ErrInitData    = errors.New("invalid Telegram authorization")
	ErrCredentials = errors.New("Telegram owner authorization is unavailable")
	fieldName      = regexp.MustCompile(`^[A-Za-z0-9_]{1,64}$`)
	decimalID      = regexp.MustCompile(`^[0-9]+$`)
)

const maxOwnerID int64 = (1 << 52) - 1

type User struct {
	ID int64 `json:"id"`
}

// ValidateInitData follows core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app.
// Every decoded query field except hash participates in the bot-token HMAC,
// including signature when Telegram supplies it. initDataUnsafe is never used.
func ValidateInitData(raw, botToken string, expectedOwner int64, now time.Time) (User, error) {
	if expectedOwner <= 0 || expectedOwner > maxOwnerID || botToken == "" || len(botToken) > 256 {
		return User{}, ErrCredentials
	}
	if len(raw) == 0 || len(raw) > 16384 || !utf8.ValidString(raw) {
		return User{}, ErrInitData
	}
	query, err := url.ParseQuery(raw)
	if err != nil || len(query) < 3 || len(query) > 64 {
		return User{}, ErrInitData
	}
	keys := make([]string, 0, len(query)-1)
	for key, values := range query {
		if !fieldName.MatchString(key) || len(values) != 1 || !utf8.ValidString(values[0]) ||
			strings.ContainsAny(values[0], "\x00\r\n") {
			return User{}, ErrInitData
		}
		if key != "hash" {
			keys = append(keys, key)
		}
	}
	received, err := hex.DecodeString(query.Get("hash"))
	if err != nil || len(received) != sha256.Size || len(query.Get("hash")) != sha256.Size*2 {
		return User{}, ErrInitData
	}
	sort.Strings(keys)
	parts := make([]string, 0, len(keys))
	for _, key := range keys {
		parts = append(parts, key+"="+query.Get(key))
	}
	secret := hmac.New(sha256.New, []byte("WebAppData"))
	_, _ = secret.Write([]byte(botToken))
	check := hmac.New(sha256.New, secret.Sum(nil))
	_, _ = check.Write([]byte(strings.Join(parts, "\n")))
	if !hmac.Equal(received, check.Sum(nil)) {
		return User{}, ErrInitData
	}
	stamp := query.Get("auth_date")
	if !decimalID.MatchString(stamp) {
		return User{}, ErrInitData
	}
	issued, err := strconv.ParseInt(stamp, 10, 64)
	if err != nil || issued <= 0 || issued < now.Unix()-300 || issued > now.Unix()+30 {
		return User{}, ErrInitData
	}
	// Sender denotes the private chat with the user opening a direct link.
	if kind := query.Get("chat_type"); kind != "" && kind != "private" && kind != "sender" {
		return User{}, ErrInitData
	}
	if query.Get("chat") != "" { // Telegram's chat object describes a group/channel.
		return User{}, ErrInitData
	}
	object, err := uniqueObject(query.Get("user"))
	if err != nil {
		return User{}, ErrInitData
	}
	var decodedID any
	idDecoder := json.NewDecoder(strings.NewReader(string(object["id"])))
	idDecoder.UseNumber()
	if err = idDecoder.Decode(&decodedID); err != nil {
		return User{}, ErrInitData
	}
	id, numeric := decodedID.(json.Number)
	if !numeric || !decimalID.MatchString(id.String()) {
		return User{}, ErrInitData
	}
	owner, err := strconv.ParseInt(id.String(), 10, 64)
	if err != nil || owner != expectedOwner || owner <= 0 || owner > maxOwnerID {
		return User{}, ErrInitData
	}
	var bot bool
	if rawBot, exists := object["is_bot"]; exists &&
		(string(rawBot) == "null" || json.Unmarshal(rawBot, &bot) != nil || bot) {
		return User{}, ErrInitData
	}
	return User{ID: owner}, nil
}

func uniqueObject(raw string) (map[string]json.RawMessage, error) {
	decoder := json.NewDecoder(strings.NewReader(raw))
	start, err := decoder.Token()
	if err != nil || start != json.Delim('{') {
		return nil, ErrInitData
	}
	result := make(map[string]json.RawMessage)
	for decoder.More() {
		key, err := decoder.Token()
		name, ok := key.(string)
		if err != nil || !ok || len(name) > 128 || len(result) >= 64 {
			return nil, ErrInitData
		}
		if _, duplicate := result[name]; duplicate {
			return nil, ErrInitData
		}
		var value json.RawMessage
		if decoder.Decode(&value) != nil {
			return nil, ErrInitData
		}
		result[name] = value
	}
	end, err := decoder.Token()
	if err != nil || end != json.Delim('}') {
		return nil, ErrInitData
	}
	if _, err := decoder.Token(); err != io.EOF {
		return nil, ErrInitData
	}
	return result, nil
}
