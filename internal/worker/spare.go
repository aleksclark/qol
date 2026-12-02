package worker

import (
	"context"
	"io"
	"sync"
)

type startedProcess struct {
	input  io.WriteCloser
	output io.ReadCloser
	wait   func() error
	cancel context.CancelFunc
}

type SpareProcessor struct {
	inner LiveProcessor
	mu    sync.Mutex
	base  context.Context
	spare *startedProcess
}

func NewSpareProcessor(inner LiveProcessor) *SpareProcessor {
	return &SpareProcessor{inner: inner}
}

func (p *SpareProcessor) Warm(ctx context.Context) {
	p.mu.Lock()
	p.base = ctx
	p.mu.Unlock()
	p.refill()
}

func (p *SpareProcessor) refill() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.base == nil || p.base.Err() != nil || p.spare != nil {
		return
	}
	ctx, cancel := context.WithCancel(p.base)
	input, output, wait, err := p.inner.Start(ctx)
	if err != nil {
		cancel()
		return
	}
	p.spare = &startedProcess{input: input, output: output, wait: wait, cancel: cancel}
}

func (p *SpareProcessor) Start(ctx context.Context) (io.WriteCloser, io.ReadCloser, func() error, error) {
	p.mu.Lock()
	spare := p.spare
	p.spare = nil
	p.mu.Unlock()
	defer func() { go p.refill() }()
	if spare == nil {
		return p.inner.Start(ctx)
	}
	finished := make(chan struct{})
	go func() {
		select {
		case <-ctx.Done():
			spare.cancel()
		case <-finished:
		}
	}()
	wait := func() error {
		err := spare.wait()
		close(finished)
		spare.cancel()
		return err
	}
	return spare.input, spare.output, wait, nil
}

var _ LiveProcessor = (*SpareProcessor)(nil)
