package eventbus

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"

	qol "github.com/aleksclark/qol"
	qolv1 "github.com/aleksclark/qol/gen/qol/v1"
	"github.com/aleksclark/qol/internal/wire"
	"github.com/nats-io/nats.go"
	"google.golang.org/protobuf/proto"
)

const DefaultPrefix = "qol."

type Bus struct {
	conn   *nats.Conn
	prefix string
	mu     sync.Mutex
	counts map[string]uint64
}

type TopicActivity struct {
	Subject    string
	EventCount uint64
}

type subscription struct {
	nats *nats.Subscription
	done chan struct{}
	once sync.Once
	mu   sync.Mutex
	err  error
}

func New(connection *nats.Conn) (*Bus, error) {
	return NewWithPrefix(connection, DefaultPrefix)
}

func NewWithPrefix(connection *nats.Conn, prefix string) (*Bus, error) {
	if connection == nil {
		return nil, errors.New("NATS connection is required")
	}
	if !strings.HasSuffix(prefix, ".") || strings.ContainsAny(prefix, " *>") || strings.HasPrefix(prefix, ".") {
		return nil, fmt.Errorf("NATS subject prefix %q must be dot-terminated tokens without wildcards", prefix)
	}
	return &Bus{conn: connection, prefix: prefix, counts: make(map[string]uint64)}, nil
}

func (b *Bus) WatchActivity() error {
	_, err := b.conn.Subscribe(b.prefix+"graph.>", func(message *nats.Msg) {
		b.mu.Lock()
		b.counts[message.Subject]++
		b.mu.Unlock()
	})
	if err != nil {
		return fmt.Errorf("watch graph activity: %w", err)
	}
	return nil
}

func (b *Bus) TopicActivity() ([]TopicActivity, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	activity := make([]TopicActivity, 0, len(b.counts))
	for topic, count := range b.counts {
		activity = append(activity, TopicActivity{Subject: topic, EventCount: count})
	}
	return activity, nil
}

func (b *Bus) Publish(ctx context.Context, event qol.Event) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	message, err := wire.EventToProto(event)
	if err != nil {
		return err
	}
	payload, err := proto.Marshal(message)
	if err != nil {
		return fmt.Errorf("marshal event: %w", err)
	}
	return b.conn.Publish(b.subject(event.Channel), payload)
}

func (b *Bus) Subscribe(ctx context.Context, channel string, opts qol.SubscribeOptions, handler qol.Handler) (qol.Subscription, error) {
	if channel == "" {
		return nil, errors.New("subscription channel is required")
	}
	result := &subscription{done: make(chan struct{})}
	callback := func(message *nats.Msg) {
		event, err := decode(message.Data)
		if err != nil {
			slog.Error("drop undecodable event", "subject", message.Subject, "error", err)
			return
		}
		if err := handler(ctx, event); err != nil {
			slog.Error("event handler failed", "subject", message.Subject, "session", event.SessionID, "sequence", event.Seq, "error", err)
		}
	}
	var err error
	if opts.Group == "" {
		result.nats, err = b.conn.Subscribe(b.subject(channel), callback)
	} else {
		result.nats, err = b.conn.QueueSubscribe(b.subject(channel), opts.Group, callback)
	}
	if err != nil {
		return nil, err
	}
	go func() {
		<-ctx.Done()
		result.setError(ctx.Err())
		_ = result.Close()
	}()
	return result, nil
}

func (s *subscription) Close() error {
	var err error
	s.once.Do(func() {
		if s.nats != nil {
			err = s.nats.Unsubscribe()
		}
		close(s.done)
	})
	return err
}

func (s *subscription) Done() <-chan struct{} {
	return s.done
}

func (s *subscription) Err() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.err
}

func (s *subscription) setError(err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !errors.Is(err, context.Canceled) {
		s.err = err
	}
}

func (b *Bus) subject(channel string) string {
	return b.prefix + channel
}

func decode(payload []byte) (qol.Event, error) {
	message := new(qolv1.Event)
	if err := proto.Unmarshal(payload, message); err != nil {
		return qol.Event{}, err
	}
	return wire.EventFromProto(message)
}

var _ qol.Bus = (*Bus)(nil)
