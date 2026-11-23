package gateway

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
)

// uniqueJSON rejects ambiguous command fields before Go can apply last-key-wins.
func uniqueJSON(raw []byte) error {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var visit func(int) error
	visit = func(depth int) error {
		if depth > 20 {
			return errors.New("JSON nesting limit")
		}
		token, err := decoder.Token()
		if err != nil {
			return err
		}
		if delimiter, composite := token.(json.Delim); composite {
			switch delimiter {
			case '{':
				seen := make(map[string]bool)
				for decoder.More() {
					token, err := decoder.Token()
					key, ok := token.(string)
					if err != nil || !ok || seen[key] || len(seen) >= 1000 {
						return errors.New("ambiguous JSON object")
					}
					seen[key] = true
					if err := visit(depth + 1); err != nil {
						return err
					}
				}
				closing, err := decoder.Token()
				if err != nil || closing != json.Delim('}') {
					return errors.New("invalid JSON object")
				}
			case '[':
				count := 0
				for decoder.More() {
					count++
					if count > 20000 {
						return errors.New("JSON array limit")
					}
					if err := visit(depth + 1); err != nil {
						return err
					}
				}
				closing, err := decoder.Token()
				if err != nil || closing != json.Delim(']') {
					return errors.New("invalid JSON array")
				}
			default:
				return errors.New("invalid JSON delimiter")
			}
		}
		return nil
	}
	if err := visit(0); err != nil {
		return err
	}
	if _, err := decoder.Token(); err != io.EOF {
		return errors.New("trailing JSON data")
	}
	return nil
}
