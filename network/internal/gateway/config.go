package gateway

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/url"
	"strconv"
	"strings"
)

type Config struct {
	BackendURL    string `json:"backend_url"`
	BackendToken  string `json:"backend_token"`
	EgressToken   string `json:"egress_token"`
	Listen        string `json:"listen"`
	PublicOrigin  string `json:"public_origin,omitempty"`
	TelegramToken string `json:"telegram_token,omitempty"`
	OwnerID       int64  `json:"owner_id,omitempty"`
}

func ParseConfig(raw []byte) (Config, error) {
	var config Config
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if len(raw) > 65536 || uniqueJSON(raw) != nil || decoder.Decode(&config) != nil {
		return config, errors.New("invalid gateway configuration")
	}
	var extra any
	if decoder.Decode(&extra) != io.EOF {
		return config, errors.New("invalid gateway configuration")
	}
	return config, config.Validate()
}

func (c *Config) Validate() error {
	backend, err := url.Parse(c.BackendURL)
	if err != nil || backend.Scheme != "http" || backend.Hostname() != "127.0.0.1" ||
		backend.User != nil || backend.Path != "" || backend.RawQuery != "" || backend.Fragment != "" ||
		backend.RawPath != "" || backend.Opaque != "" || strings.ContainsAny(c.BackendURL, "?#") || !validPort(backend.Port(), false) {
		return errors.New("backend must be literal private loopback")
	}
	if c.Listen == "" {
		c.Listen = "127.0.0.1:0"
	}
	host, port, err := net.SplitHostPort(c.Listen)
	if err != nil || host != "127.0.0.1" || !validPort(port, true) {
		return errors.New("frontend must listen on literal loopback")
	}
	for _, token := range []string{c.BackendToken, c.EgressToken} {
		if len(token) < 32 || len(token) > 512 || strings.ContainsAny(token, "\r\n\x00") {
			return errors.New("private gateway capability is invalid")
		}
	}
	if c.BackendToken == c.EgressToken {
		return errors.New("gateway capabilities must be distinct")
	}
	if c.PublicOrigin != "" {
		origin, err := url.Parse(c.PublicOrigin)
		if err != nil || origin.Scheme != "https" || origin.Hostname() == "" || origin.User != nil ||
			origin.RawQuery != "" || origin.Fragment != "" || origin.Path != "" || origin.Opaque != "" ||
			origin.RawPath != "" || strings.ContainsAny(c.PublicOrigin, "\\\r\n?#") ||
			origin.Host != strings.ToLower(origin.Host) || origin.Port() != "" && !validPort(origin.Port(), false) {
			return errors.New("public origin must be an exact HTTPS origin")
		}
	}
	return nil
}

func validPort(raw string, allowZero bool) bool {
	value, err := strconv.Atoi(raw)
	return err == nil && value <= 65535 && (value > 0 || allowZero && value == 0) && strconv.Itoa(value) == raw
}
