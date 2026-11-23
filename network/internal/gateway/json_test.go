package gateway

import (
	"strings"
	"testing"
)

func TestStrictJSONRejectsDuplicateFieldsAndExcessiveNesting(t *testing.T) {
	for _, raw := range []string{
		`{"args":[],"args":["different"]}`,
		`{"init_data":"first","init_data":"second"}`,
		`{"token":"first","token":"second"}`,
		`{"args":[{"risk":1,"risk":2}]}`,
		`{"valid":1} {"trailing":2}`,
		strings.Repeat("[", 22) + "0" + strings.Repeat("]", 22),
	} {
		if uniqueJSON([]byte(raw)) == nil {
			t.Fatal("ambiguous JSON accepted")
		}
	}
	if uniqueJSON([]byte(`{"args":[{"risk":".02"},1,true,null],"empty":{}}`)) != nil {
		t.Fatal("valid JSON rejected")
	}
}
