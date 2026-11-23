package tgauth

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"testing"
	"time"
)

const testBotToken = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijk-12345"
const testOwner int64 = 1234567890152

func signed(fields url.Values) string {
	keys := make([]string, 0, len(fields))
	for key := range fields {
		if key != "hash" {
			keys = append(keys, key)
		}
	}
	sort.Strings(keys)
	parts := make([]string, 0, len(keys))
	for _, key := range keys {
		parts = append(parts, key+"="+fields.Get(key))
	}
	secret := hmac.New(sha256.New, []byte("WebAppData"))
	_, _ = secret.Write([]byte(testBotToken))
	check := hmac.New(sha256.New, secret.Sum(nil))
	_, _ = check.Write([]byte(strings.Join(parts, "\n")))
	fields.Set("hash", hex.EncodeToString(check.Sum(nil)))
	return fields.Encode()
}

func fieldsAt(now time.Time) url.Values {
	return url.Values{
		"auth_date": {strconv.FormatInt(now.Unix(), 10)},
		"user":      {fmt.Sprintf(`{"id":%d,"first_name":"Owner","is_bot":false}`, testOwner)},
		"query_id":  {"inert-test-query"},
	}
}

func TestIndependentPythonHMACVectorAndEverySignedField(t *testing.T) {
	// Independently generated with Python's hashlib/hmac using the official
	// Telegram algorithm, not this package's signing helper.
	const vector = "auth_date=1800000000&query_id=offline-query&user=%7B%22id%22%3A1234567890152%2C%22first_name%22%3A%22%D0%9E%D0%BB%D0%B5%D0%B3%22%2C%22is_bot%22%3Afalse%7D&signature=offline-signature&hash=48e683be1bf4cd9760d8a04438be76e8af2a7972a1f27a348b6ca6259b4f786d"
	now := time.Unix(1800000000, 0)
	user, err := ValidateInitData(vector, testBotToken, testOwner, now)
	if err != nil || user.ID != testOwner {
		t.Fatalf("valid independent vector rejected: %v", err)
	}
	for _, tampered := range []string{
		strings.Replace(vector, "offline-query", "forged-query", 1),
		strings.Replace(vector, "offline-signature", "forged-signature", 1),
		strings.Replace(vector, "1234567890152", "1234567890153", 1),
		vector + "&extra=unsigned",
	} {
		if _, err := ValidateInitData(tampered, testBotToken, testOwner, now); err == nil {
			t.Fatal("a tampered signed field was accepted")
		}
	}
	if _, err := ValidateInitData(vector, testBotToken+"different", testOwner, now); err == nil {
		t.Fatal("another bot's signature was accepted")
	}
}

func TestAuthDateAndOwnerBoundaries(t *testing.T) {
	now := time.Unix(1800000000, 0)
	for _, offset := range []int64{-301, -300, 0, 30, 31} {
		t.Run(strconv.FormatInt(offset, 10), func(t *testing.T) {
			fields := fieldsAt(now.Add(time.Duration(offset) * time.Second))
			_, err := ValidateInitData(signed(fields), testBotToken, testOwner, now)
			if (err == nil) != (offset >= -300 && offset <= 30) {
				t.Fatalf("unexpected date decision: %v", err)
			}
		})
	}
	for _, owner := range []int64{0, -1, testOwner + 1, maxOwnerID + 1} {
		if _, err := ValidateInitData(signed(fieldsAt(now)), testBotToken, owner, now); err == nil {
			t.Fatal("an invalid or foreign owner was accepted")
		}
	}
}

func TestSignedMalformedUserIdentifiersAndJSONAreRejected(t *testing.T) {
	now := time.Unix(1800000000, 0)
	for _, user := range []string{
		`null`, `[]`, `{}`, `{"id":"1234567890152"}`, `{"id":1234567890152.0}`,
		`{"id":1.234567890152e12}`, `{"id":true}`, `{"id":-1234567890152}`,
		`{"id":1234567890152,"id":1234567890152}`, `{"id":1234567890152} {}`,
		`{"id":1234567890152,"is_bot":true}`, `{"id":1234567890152,"is_bot":"false"}`,
		`{"id":1234567890152,"is_bot":null}`, `{"id":`,
	} {
		t.Run(user, func(t *testing.T) {
			fields := fieldsAt(now)
			fields.Set("user", user)
			if _, err := ValidateInitData(signed(fields), testBotToken, testOwner, now); err == nil {
				t.Fatal("malformed user data was accepted")
			}
		})
	}
}

func TestAmbiguousQueriesAndNonPrivateContextAreRejected(t *testing.T) {
	now := time.Unix(1800000000, 0)
	valid := signed(fieldsAt(now))
	for _, raw := range []string{
		valid + "&auth_date=1800000000", valid + "&%61uth_date=1800000000",
		valid + "&user=%7B%7D", valid + "&hash=" + strings.Repeat("0", 64),
		valid + "&bad=%xx", valid + "&bad=%FF", valid + "&bad;key=value",
		"", strings.Repeat("x", 16385),
	} {
		if _, err := ValidateInitData(raw, testBotToken, testOwner, now); err == nil {
			t.Fatal("ambiguous/invalid query was accepted")
		}
	}
	for _, kind := range []string{"group", "supergroup", "channel"} {
		fields := fieldsAt(now)
		fields.Set("chat_type", kind)
		if _, err := ValidateInitData(signed(fields), testBotToken, testOwner, now); err == nil {
			t.Fatal("a non-private Mini App context was accepted")
		}
	}
	for _, kind := range []string{"", "private", "sender"} {
		fields := fieldsAt(now)
		fields.Set("chat_type", kind)
		if _, err := ValidateInitData(signed(fields), testBotToken, testOwner, now); err != nil {
			t.Fatal(err)
		}
	}
	fields := fieldsAt(now)
	fields.Set("chat", `{"type":"group","id":-123}`)
	if _, err := ValidateInitData(signed(fields), testBotToken, testOwner, now); err == nil {
		t.Fatal("group chat accepted")
	}
}
