package eventbus_test

import (
	"testing"

	"github.com/aleksclark/qol/internal/eventbus"
	"github.com/nats-io/nats.go"
)

func TestConnectRejectsIncompleteConfiguration(t *testing.T) {
	for name, options := range map[string]eventbus.ConnectOptions{
		"no url":           {URLs: " "},
		"user only":        {URLs: "nats://127.0.0.1:1", User: "qol"},
		"password only":    {URLs: "nats://127.0.0.1:1", Password: "secret"},
		"unreachable":      {URLs: "nats://127.0.0.1:1"},
		"unreachable auth": {URLs: "nats://127.0.0.1:1,nats://127.0.0.1:2", User: "qol", Password: "secret"},
	} {
		if connection, err := eventbus.Connect(options); err == nil {
			connection.Close()
			t.Fatalf("%s: expected an error", name)
		}
	}
}

func TestSubjectPrefixMustBeAPlainNamespace(t *testing.T) {
	connection := &nats.Conn{}
	for _, prefix := range []string{"qol.", "qol.e2e.split."} {
		if _, err := eventbus.NewWithPrefix(connection, prefix); err != nil {
			t.Fatalf("%q: %v", prefix, err)
		}
	}
	for _, prefix := range []string{"", "qol", ".qol.", "qol.*.", "qol.>.", "qol e2e."} {
		if _, err := eventbus.NewWithPrefix(connection, prefix); err == nil {
			t.Fatalf("%q must be rejected", prefix)
		}
	}
}
