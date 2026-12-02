package e2e_test

import (
	"context"
	"os"
	"strings"
	"sync"
	"testing"

	qol "github.com/aleksclark/qol"
	"github.com/aleksclark/qol/internal/eventbus"
)

type graphBus interface {
	qol.Bus
	channel(name string) []qol.Event
}

var recordedChannels = []string{
	qol.ChannelASRText, qol.ChannelTranslationText, qol.ChannelTTSAudio, qol.ChannelTranslateControl,
	qol.ChannelRecordENCompleted, qol.ChannelRecordESCompleted,
}

type natsRecorder struct {
	*eventbus.Bus
	session string
	mu      sync.Mutex
	events  map[string][]qol.Event
}

func (r *natsRecorder) channel(name string) []qol.Event {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]qol.Event(nil), r.events[name]...)
}

func graphBusFromEnv(t *testing.T, ctx context.Context, session string) graphBus {
	t.Helper()
	url := os.Getenv("QOL_E2E_NATS_URL")
	if url == "" {
		return newMemoryBus()
	}
	connection, err := eventbus.Connect(eventbus.ConnectOptions{URLs: url, User: os.Getenv("QOL_E2E_NATS_USER"), Password: os.Getenv("QOL_E2E_NATS_PASSWORD"), Name: "qol-e2e"})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(connection.Close)
	bus, err := eventbus.NewWithPrefix(connection, envOr("QOL_E2E_NATS_PREFIX", "qol.e2e."))
	if err != nil {
		t.Fatal(err)
	}
	recorder := &natsRecorder{Bus: bus, session: session, events: make(map[string][]qol.Event)}
	for _, channel := range recordedChannels {
		if _, err := bus.Subscribe(ctx, channel, qol.SubscribeOptions{}, func(_ context.Context, event qol.Event) error {
			if event.SessionID != session {
				return nil
			}
			recorder.mu.Lock()
			recorder.events[event.Channel] = append(recorder.events[event.Channel], event)
			recorder.mu.Unlock()
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	}
	if err := connection.Flush(); err != nil {
		t.Fatal(err)
	}
	return recorder
}

func localStages(value string) func(string) bool {
	value = strings.TrimSpace(value)
	if value == "" || value == "all" {
		return func(string) bool { return true }
	}
	selected := map[string]bool{}
	for _, name := range strings.Split(value, ",") {
		selected[strings.TrimSpace(name)] = true
	}
	return func(name string) bool { return selected[name] }
}
