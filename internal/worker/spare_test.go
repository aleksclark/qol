package worker_test

import (
	"context"
	"io"
	"sync"
	"testing"
	"time"

	"github.com/aleksclark/qol/internal/worker"
)

type countingProcessor struct {
	mu       sync.Mutex
	starts   int
	contexts []context.Context
}

func (p *countingProcessor) Start(ctx context.Context) (io.WriteCloser, io.ReadCloser, func() error, error) {
	p.mu.Lock()
	p.starts++
	p.contexts = append(p.contexts, ctx)
	p.mu.Unlock()
	return liveFunc(func(input io.Reader, output io.Writer) error {
		_, err := io.Copy(output, input)
		return err
	}).Start(ctx)
}

func (p *countingProcessor) snapshot() (int, []context.Context) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.starts, append([]context.Context(nil), p.contexts...)
}

func TestSpareProcessorHandsOverAStartedProcessAndRefills(t *testing.T) {
	inner := &countingProcessor{}
	spare := worker.NewSpareProcessor(inner)
	base, stop := context.WithCancel(context.Background())
	defer stop()
	spare.Warm(base)
	if starts, _ := inner.snapshot(); starts != 1 {
		t.Fatalf("warming must start one process ahead of any stream, got %d", starts)
	}
	session, cancel := context.WithCancel(context.Background())
	input, output, wait, err := spare.Start(session)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := input.Write([]byte("hola")); err != nil {
		t.Fatal(err)
	}
	buffer := make([]byte, 4)
	if _, err := io.ReadFull(output, buffer); err != nil || string(buffer) != "hola" {
		t.Fatalf("the handed-over process must work: %q %v", buffer, err)
	}
	deadline := time.Now().Add(time.Second)
	for {
		starts, _ := inner.snapshot()
		if starts == 2 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("a new spare must be started after the hand-over, got %d starts", starts)
		}
		time.Sleep(time.Millisecond)
	}
	_, contexts := inner.snapshot()
	cancel()
	select {
	case <-contexts[0].Done():
	case <-time.After(time.Second):
		t.Fatal("cancelling the stream must stop the process it was given")
	}
	if contexts[1].Err() != nil {
		t.Fatal("the next spare must keep running")
	}
	_ = input.Close()
	_ = wait()
}
