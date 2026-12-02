package worker_test

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	qol "github.com/aleksclark/qol"
	"github.com/aleksclark/qol/internal/evaluation"
	"github.com/aleksclark/qol/internal/wire"
	"github.com/aleksclark/qol/internal/worker"
)

type fakeTranslator struct {
	mu       sync.Mutex
	requests []qol.TranslatorRequest
	turns    map[uint64]string
}

func (f *fakeTranslator) Start(ctx context.Context) (io.WriteCloser, io.ReadCloser, func() error, error) {
	return liveFunc(func(input io.Reader, output io.Writer) error {
		reader := bufio.NewReader(input)
		for {
			request, err := wire.ReadTranslatorRequest(reader)
			if errors.Is(err, io.EOF) {
				return nil
			}
			if err != nil {
				return err
			}
			f.mu.Lock()
			f.requests = append(f.requests, request)
			if f.turns == nil {
				f.turns = map[uint64]string{}
			}
			text := ""
			switch request.Kind {
			case qol.TranslatorTurn:
				f.turns[request.TurnID] = request.Text
				switch {
				case request.Text == "" || strings.HasSuffix(request.Text, "..."):
				case request.TargetRatio > 0 && request.TargetRatio < 1:
					text = "breve:" + strings.TrimRight(request.Text, ".")
				default:
					text = "es:" + request.Text
				}
			case qol.TranslatorCondense:
				var parts []string
				for _, turn := range request.TurnIDs {
					parts = append(parts, f.turns[turn])
				}
				text = fmt.Sprintf("corto(%s)", strings.Join(parts, "+"))
			}
			turns := uint32(len(f.turns))
			f.mu.Unlock()
			if err := wire.WriteTranslatorResponse(output, qol.TranslatorResponse{Text: text, ContextTurns: turns}); err != nil {
				return err
			}
		}
	}).Start(ctx)
}

func (f *fakeTranslator) kinds() []qol.TranslatorRequestKind {
	f.mu.Lock()
	defer f.mu.Unlock()
	var kinds []qol.TranslatorRequestKind
	for _, request := range f.requests {
		kinds = append(kinds, request.Kind)
	}
	return kinds
}

func publishEnglish(t *testing.T, bus *memoryBus, sequence uint64, span qol.Span, text string, final bool) {
	t.Helper()
	payload, err := wire.MarshalText(qol.Text{Text: text, Final: final, Language: "en", Prosody: &qol.Prosody{RelativeRate: 1.1}})
	if err != nil {
		t.Fatal(err)
	}
	if err := bus.Publish(context.Background(), qol.Event{ID: fmt.Sprintf("en-%d", sequence), SessionID: "session", Channel: qol.ChannelASRText, Type: qol.TypeTextFinal, Seq: sequence, Span: span, ProducedAt: time.Now(), Encoding: qol.EncodingProtobuf, Payload: payload}); err != nil {
		t.Fatal(err)
	}
}

func publishControl(t *testing.T, bus *memoryBus, sequence uint64, control qol.Control) {
	t.Helper()
	payload, err := wire.MarshalControl(control)
	if err != nil {
		t.Fatal(err)
	}
	if err := bus.Publish(context.Background(), qol.Event{ID: fmt.Sprintf("control-%d", sequence), SessionID: "session", Channel: qol.ChannelTranslateControl, Type: qol.TypeControl, Seq: sequence, ProducedAt: time.Now(), Encoding: qol.EncodingProtobuf, Payload: payload}); err != nil {
		t.Fatal(err)
	}
}

func translations(t *testing.T, bus *memoryBus) []qol.Translation {
	t.Helper()
	var result []qol.Translation
	for _, event := range bus.channel(qol.ChannelTranslationText) {
		translation, err := wire.UnmarshalTranslation(event.Payload)
		if err != nil {
			t.Fatal(err)
		}
		result = append(result, translation)
	}
	return result
}

func TestStreamingTranslatorCarriesContextAndCondensesOnControl(t *testing.T) {
	llm := &fakeTranslator{}
	bus := newMemoryBus()
	runStages(t, bus, worker.NewStreamingTranslate(llm))
	publishEnglish(t, bus, 0, qol.Span{Start: 0, End: seconds(1)}, "so here is the...", false)
	publishEnglish(t, bus, 1, qol.Span{Start: seconds(1), End: seconds(2)}, "thing", false)
	publishEnglish(t, bus, 2, qol.Span{Start: seconds(2), End: seconds(3)}, "we sell homes", false)
	publishControl(t, bus, 0, qol.Control{Kind: qol.ControlCondense, TargetSequences: []uint64{0, 1}, TargetRatio: 0.6})
	publishControl(t, bus, 1, qol.Control{Kind: qol.ControlCondense, TargetSequences: []uint64{1}, TargetRatio: 0.6})
	publishControl(t, bus, 2, qol.Control{Kind: qol.ControlSummarize})
	publishControl(t, bus, 3, qol.Control{Kind: qol.ControlGlossary, Glossary: []qol.GlossaryEntry{{Source: "Peter", Target: "Pedro"}}})
	publishEnglish(t, bus, 3, qol.Span{Start: seconds(3), End: seconds(3)}, " ", true)

	events := bus.channel(qol.ChannelTranslationText)
	got := translations(t, bus)
	if len(got) != 4 {
		t.Fatalf("expected two translations, one replacement, and an end marker: %#v", got)
	}
	if got[0].Text != "es:thing" || events[0].Span != (qol.Span{Start: 0, End: seconds(2)}) || got[0].Prosody == nil {
		t.Fatalf("held fragments must merge into the next output: %#v %+v", got[0], events[0].Span)
	}
	if got[1].Text != "es:we sell homes" || events[1].Span.Start != seconds(2) {
		t.Fatalf("unexpected second translation: %#v", got[1])
	}
	if got[2].Text != "corto(so here is the...+thing+we sell homes)" || !slices.Equal(got[2].Replaces, []uint64{0, 1}) || events[2].Span != (qol.Span{Start: 0, End: seconds(3)}) {
		t.Fatalf("condense must replace the requested outputs: %#v %+v", got[2], events[2].Span)
	}
	if !got[3].Final {
		t.Fatalf("expected end marker: %#v", got[3])
	}
	want := []qol.TranslatorRequestKind{qol.TranslatorTurn, qol.TranslatorTurn, qol.TranslatorTurn, qol.TranslatorCondense, qol.TranslatorSummarize, qol.TranslatorGlossary, qol.TranslatorEnd}
	if kinds := llm.kinds(); !slices.Equal(kinds, want) {
		t.Fatalf("unexpected translator requests: %v", kinds)
	}
	if telemetry := lastTelemetry(t, bus, "translate"); telemetry.ContextTurns == 0 {
		t.Fatalf("translator must report its context: %+v", telemetry)
	}
}

func publishTelemetry(t *testing.T, bus *memoryBus, sequence uint64, telemetry qol.Telemetry) {
	t.Helper()
	payload, err := wire.MarshalTelemetry(telemetry)
	if err != nil {
		t.Fatal(err)
	}
	if err := bus.Publish(context.Background(), qol.Event{ID: fmt.Sprintf("%s-%d", telemetry.Stage, sequence), SessionID: "session", Channel: qol.ChannelTelemetry, Type: qol.TypeTelemetry, Seq: sequence, ProducedAt: time.Now(), Encoding: qol.EncodingProtobuf, Payload: payload}); err != nil {
		t.Fatal(err)
	}
}

func controls(t *testing.T, bus *memoryBus) []qol.Control {
	t.Helper()
	var result []qol.Control
	for _, event := range bus.channel(qol.ChannelTranslateControl) {
		control, err := wire.UnmarshalControl(event.Payload)
		if err != nil {
			t.Fatal(err)
		}
		result = append(result, control)
	}
	return result
}

func TestConductorCondensesBacklogAndSummarizesContext(t *testing.T) {
	bus := newMemoryBus()
	runStages(t, bus, worker.NewConductor(worker.ConductorOptions{CondenseLag: 5 * time.Second, SummarizeTurns: 3}))
	publishTelemetry(t, bus, 0, qol.Telemetry{Stage: "tts", QueuedSequences: []uint64{4, 5, 6}, ProjectedLagSeconds: 4})
	publishTelemetry(t, bus, 1, qol.Telemetry{Stage: "tts", QueuedSequences: []uint64{4, 5, 6}, ProjectedLagSeconds: 7})
	publishTelemetry(t, bus, 2, qol.Telemetry{Stage: "tts", QueuedSequences: []uint64{4, 5, 6, 7, 8}, ProjectedLagSeconds: 8})
	publishTelemetry(t, bus, 0, qol.Telemetry{Stage: "translate", ContextTurns: 3})
	publishTelemetry(t, bus, 1, qol.Telemetry{Stage: "translate", ContextTurns: 4})
	publishTelemetry(t, bus, 2, qol.Telemetry{Stage: "translate", ContextTurns: 1})
	publishTelemetry(t, bus, 3, qol.Telemetry{Stage: "translate", ContextTurns: 3})
	got := controls(t, bus)
	if len(got) != 3 {
		t.Fatalf("expected one condense and two summarize directives: %#v", got)
	}
	if got[0].Kind != qol.ControlCondense || !slices.Equal(got[0].TargetSequences, []uint64{5, 6}) || got[0].TargetRatio != worker.DefaultCondenseRatio {
		t.Fatalf("condense must protect the next item and stay within cooldown: %#v", got[0])
	}
	if got[1].Kind != qol.ControlSummarize || got[2].Kind != qol.ControlSummarize {
		t.Fatalf("summarize must fire once per threshold crossing: %#v", got[1:])
	}
}

func TestControlLoopReplacesBacklogBeforeItIsSpoken(t *testing.T) {
	llm := &fakeTranslator{}
	synth := &synthesizer{}
	bus := newAsyncBus()
	options := worker.DefaultSpeechOptions()
	options.Timeline = worker.Timeline{Delay: time.Second}
	options.Coalesce = false
	runStages(t, bus, worker.NewStreamingTranslate(llm), worker.NewTTS(synth, options), worker.NewConductor(worker.ConductorOptions{CondenseLag: time.Second}))
	publishTelemetry(t, bus, 0, qol.Telemetry{Stage: "prosody", ConsumedThrough: 0})
	for index, text := range []string{"first", "second", "third", "fourth", "fifth"} {
		start := seconds(float64(index) * 2)
		publishEnglish(t, bus, uint64(index), qol.Span{Start: start, End: start + seconds(2)}, text, false)
	}
	deadline := time.Now().Add(2 * time.Second)
	for !slices.ContainsFunc(translations(t, bus), func(translation qol.Translation) bool { return len(translation.Replaces) > 0 }) {
		if time.Now().After(deadline) {
			t.Fatalf("the conductor never condensed the backlog: %#v", controls(t, bus))
		}
		time.Sleep(time.Millisecond)
	}
	time.Sleep(50 * time.Millisecond)
	publishTelemetry(t, bus, 1, qol.Telemetry{Stage: "prosody", ConsumedThrough: seconds(20)})
	publishEnglish(t, bus, 5, qol.Span{Start: seconds(10), End: seconds(10)}, " ", true)
	waitForFinal(t, bus)
	_, requests := synth.snapshot()
	var spoken []string
	for _, request := range requests {
		spoken = append(spoken, request.Text)
	}
	if len(spoken) < 2 || spoken[0] != "es:first" || !slices.ContainsFunc(spoken, func(text string) bool { return strings.HasPrefix(text, "corto(") }) {
		t.Fatalf("condensed speech must replace queued speech: %q", spoken)
	}
	for _, text := range spoken {
		if condensed, ok := strings.CutPrefix(text, "corto("); ok {
			for _, source := range strings.Split(strings.TrimSuffix(condensed, ")"), "+") {
				if slices.Contains(spoken, "es:"+source) {
					t.Fatalf("%q was spoken both in full and condensed: %q", source, spoken)
				}
			}
		}
	}
}

func TestStreamingTranslatorFlushesHeldFragmentsAtTheEnd(t *testing.T) {
	llm := &fakeTranslator{}
	bus := newMemoryBus()
	runStages(t, bus, worker.NewStreamingTranslate(llm))
	publishEnglish(t, bus, 0, qol.Span{Start: 0, End: seconds(1)}, "and the rest of the...", false)
	publishEnglish(t, bus, 1, qol.Span{Start: seconds(1), End: seconds(1)}, " ", true)
	llm.mu.Lock()
	requests := append([]qol.TranslatorRequest(nil), llm.requests...)
	llm.mu.Unlock()
	if len(requests) != 3 || requests[1].Kind != qol.TranslatorTurn || !requests[1].Final || requests[2].Kind != qol.TranslatorEnd {
		t.Fatalf("held source must be flushed with a final turn: %#v", requests)
	}
	if got := translations(t, bus); len(got) != 1 || !got[0].Final {
		t.Fatalf("nothing renderable means only the end marker: %#v", got)
	}
}

func TestTTSSpeaksWholeClausesWithNaturalGaps(t *testing.T) {
	var mu sync.Mutex
	var texts []string
	padded := liveFunc(func(input io.Reader, output io.Writer) error {
		reader := bufio.NewReader(input)
		for {
			request, err := wire.ReadSynthesisRequest(reader)
			if err != nil {
				return nil
			}
			mu.Lock()
			texts = append(texts, request.Text)
			mu.Unlock()
			pcm := make([]byte, 2*(2205+4410+2205))
			for index := 2205; index < 2205+4410; index++ {
				pcm[index*2] = 0x10
				pcm[index*2+1] = 0x27
			}
			if err := wire.WriteSynthesisChunk(output, qol.SynthesisChunk{Audio: qol.Audio{Format: speechFormat, Data: pcm}, EndOfUtterance: true}); err != nil {
				return err
			}
		}
	})
	options := worker.DefaultSpeechOptions()
	options.Timeline = worker.Timeline{}
	options.Fade = 0
	options.ClauseHold = time.Second
	options.FollowClock = false
	options.Gaps = worker.PhraseGaps{Sentence: 300 * time.Millisecond, Clause: 150 * time.Millisecond, Continuation: 50 * time.Millisecond}
	bus := newAsyncBus()
	runStages(t, bus, worker.NewTTS(padded, options))
	clock := func(at qol.MediaTime, sequence uint64) {
		publishTelemetry(t, bus, sequence, qol.Telemetry{Stage: "prosody", ConsumedThrough: at})
		time.Sleep(20 * time.Millisecond)
	}
	spoken := func() []string {
		mu.Lock()
		defer mu.Unlock()
		return append([]string(nil), texts...)
	}
	clock(seconds(0.5), 0)
	publishTranslation(t, bus, 0, qol.Span{Start: 0, End: seconds(0.1)}, qol.Translation{Text: "uno dos"})
	clock(seconds(1), 1)
	if got := spoken(); len(got) != 0 {
		t.Fatalf("an unfinished clause must wait for its continuation: %q", got)
	}
	publishTranslation(t, bus, 1, qol.Span{Start: seconds(0.1), End: seconds(0.2)}, qol.Translation{Text: "tres."})
	publishTranslation(t, bus, 2, qol.Span{Start: seconds(0.2), End: seconds(0.3)}, qol.Translation{Text: "cuatro,"})
	publishTranslation(t, bus, 3, qol.Span{Start: seconds(0.3), End: seconds(0.4)}, qol.Translation{Text: "cinco"})
	clock(seconds(1.2), 2)
	if got := spoken(); !slices.Equal(got, []string{"uno dos tres.", "cuatro,"}) {
		t.Fatalf("fragments must be spoken as whole clauses: %q", got)
	}
	clock(seconds(2.5), 3)
	publishTranslation(t, bus, 4, qol.Span{Start: seconds(0.4), End: seconds(0.4)}, qol.Translation{Text: " ", Final: true})
	waitForFinal(t, bus)
	if got := spoken(); !slices.Equal(got, []string{"uno dos tres.", "cuatro,", "cinco,"}) {
		t.Fatalf("a clause still open after the hold must be spoken alone: %q", got)
	}
	var units [][]int
	var spans []qol.Span
	for _, event := range bus.channel(qol.ChannelTTSAudio) {
		if event.Type != qol.TypeAudioPCM {
			continue
		}
		audio, err := wire.UnmarshalAudio(event.Payload)
		if err != nil {
			t.Fatal(err)
		}
		if len(spans) == 0 || spans[len(spans)-1] != event.Span {
			spans = append(spans, event.Span)
			units = append(units, nil)
		}
		units[len(units)-1] = append(units[len(units)-1], len(audio.Data))
	}
	trimmed := 2 * (4410 + 2*441)
	want := [][]int{{2 * 4410, trimmed}, {2 * 6615, trimmed}, {2 * 3307, trimmed}}
	if len(units) != 3 || !slices.Equal(units[0], want[0]) || !slices.Equal(units[1], want[1]) || !slices.Equal(units[2], want[2]) {
		t.Fatalf("expected trimmed speech separated by 300 ms after a sentence and 150 ms after a comma: %v", units)
	}
}

func TestTTSStreamsTextIntoOneOpenSentence(t *testing.T) {
	var mu sync.Mutex
	var requests []qol.SynthesisRequest
	streaming := liveFunc(func(input io.Reader, output io.Writer) error {
		reader := bufio.NewReader(input)
		for {
			request, err := wire.ReadSynthesisRequest(reader)
			if err != nil {
				return nil
			}
			mu.Lock()
			requests = append(requests, request)
			mu.Unlock()
			samples := 4410
			if request.Text == "" {
				samples = 2205
			}
			pcm := make([]byte, 2*samples)
			for index := range samples {
				pcm[index*2] = 0x10
				pcm[index*2+1] = 0x27
			}
			if err := wire.WriteSynthesisChunk(output, qol.SynthesisChunk{Audio: qol.Audio{Format: speechFormat, Data: pcm}, EndOfUtterance: true}); err != nil {
				return err
			}
		}
	})
	options := worker.DefaultSpeechOptions()
	options.Timeline = worker.Timeline{}
	options.Fade = 0
	options.StreamText = true
	options.StreamFlush = 100 * time.Millisecond
	options.Lookahead = 150 * time.Millisecond
	options.FollowClock = false
	bus := newAsyncBus()
	runStages(t, bus, worker.NewTTS(streaming, options))
	sent := func() []qol.SynthesisRequest {
		mu.Lock()
		defer mu.Unlock()
		return append([]qol.SynthesisRequest(nil), requests...)
	}
	waitRequests := func(count int) []qol.SynthesisRequest {
		t.Helper()
		deadline := time.Now().Add(2 * time.Second)
		for len(sent()) < count {
			if time.Now().After(deadline) {
				t.Fatalf("expected %d synthesis requests, got %#v", count, sent())
			}
			time.Sleep(time.Millisecond)
		}
		time.Sleep(20 * time.Millisecond)
		return sent()
	}
	publishTelemetry(t, bus, 0, qol.Telemetry{Stage: "prosody", ConsumedThrough: 0})
	publishTranslation(t, bus, 0, qol.Span{Start: 0, End: seconds(0.1)}, qol.Translation{Text: "uno dos"})
	waitRequests(1)
	publishTranslation(t, bus, 1, qol.Span{Start: seconds(0.1), End: seconds(0.2)}, qol.Translation{Text: "tres."})
	waitRequests(2)
	publishTranslation(t, bus, 2, qol.Span{Start: seconds(0.2), End: seconds(0.3)}, qol.Translation{Text: "cuatro"})
	time.Sleep(50 * time.Millisecond)
	if got := sent(); len(got) != 2 {
		t.Fatalf("a new sentence must wait for its slot even though a continuation did not: %#v", got)
	}
	publishTelemetry(t, bus, 1, qol.Telemetry{Stage: "prosody", ConsumedThrough: seconds(0.8)})
	if got := waitRequests(3); len(got) != 3 {
		t.Fatalf("an open stream must wait for the playhead before flushing: %#v", got)
	}
	publishTelemetry(t, bus, 2, qol.Telemetry{Stage: "prosody", ConsumedThrough: seconds(1)})
	waitRequests(4)
	publishTranslation(t, bus, 3, qol.Span{Start: seconds(0.3), End: seconds(0.3)}, qol.Translation{Text: " ", Final: true})
	waitForFinal(t, bus)
	want := []qol.SynthesisRequest{{Text: "uno dos", Language: "es", Open: true}, {Text: "tres.", Language: "es"}, {Text: "cuatro", Language: "es", Open: true}, {Language: "es"}}
	got := sent()
	if len(got) != len(want) {
		t.Fatalf("unexpected requests: %#v", got)
	}
	for index := range want {
		if got[index].Text != want[index].Text || got[index].Open != want[index].Open {
			t.Fatalf("request %d: want %+v, got %+v", index, want[index], got[index])
		}
	}
	var layout []int
	for _, event := range bus.channel(qol.ChannelTTSAudio) {
		if event.Type != qol.TypeAudioPCM {
			continue
		}
		audio, err := wire.UnmarshalAudio(event.Payload)
		if err != nil {
			t.Fatal(err)
		}
		samples := len(audio.Data) / 2
		if audio.Data[0] == 0 {
			samples = -samples
		}
		layout = append(layout, samples)
	}
	if !slices.Equal(layout, []int{-2205, 4410, 4410, -7717, 4410, 2205}) {
		t.Fatalf("an open sentence must continue without gaps and pause only after it ends: %v", layout)
	}
}

func TestTTSFadesASentenceWhoseAudioArrivesAfterItOpened(t *testing.T) {
	constant := func(samples int, value int16) []byte {
		pcm := make([]byte, 2*samples)
		for index := range samples {
			pcm[index*2] = byte(uint16(value))
			pcm[index*2+1] = byte(uint16(value) >> 8)
		}
		return pcm
	}
	streaming := liveFunc(func(input io.Reader, output io.Writer) error {
		reader := bufio.NewReader(input)
		for {
			request, err := wire.ReadSynthesisRequest(reader)
			if err != nil {
				return nil
			}
			chunks := [][]byte{constant(2205, 0)}
			if request.Text == "" {
				chunks = [][]byte{constant(4410, 10000), constant(256, 0)}
			}
			for index, pcm := range chunks {
				if err := wire.WriteSynthesisChunk(output, qol.SynthesisChunk{Audio: qol.Audio{Format: speechFormat, Data: pcm}, EndOfUtterance: index == len(chunks)-1}); err != nil {
					return err
				}
			}
		}
	})
	options := worker.DefaultSpeechOptions()
	options.Timeline = worker.Timeline{}
	options.StreamText = true
	bus := newAsyncBus()
	runStages(t, bus, worker.NewTTS(streaming, options))
	publishTelemetry(t, bus, 0, qol.Telemetry{Stage: "prosody", ConsumedThrough: 0})
	publishTranslation(t, bus, 0, qol.Span{Start: 0, End: seconds(0.1)}, qol.Translation{Text: "uno dos"})
	time.Sleep(50 * time.Millisecond)
	publishTranslation(t, bus, 1, qol.Span{Start: seconds(0.1), End: seconds(0.1)}, qol.Translation{Text: " ", Final: true})
	waitForFinal(t, bus)
	var samples []int16
	for _, event := range bus.channel(qol.ChannelTTSAudio) {
		if event.Type != qol.TypeAudioPCM {
			continue
		}
		audio, err := wire.UnmarshalAudio(event.Payload)
		if err != nil {
			t.Fatal(err)
		}
		samples = append(samples, evaluation.Samples(audio.Data)...)
	}
	onset := slices.IndexFunc(samples, func(sample int16) bool { return sample != 0 })
	if onset < 0 {
		t.Fatal("no speech was emitted")
	}
	if samples[onset] > 1000 || samples[onset+100] >= 10000 {
		t.Fatalf("speech that starts in a later response must still fade in: %v", samples[onset:onset+5])
	}
	if last := samples[len(samples)-1]; last != 0 {
		t.Fatalf("the sentence must fade out at its end, got %d", last)
	}
}

func TestConductorTightensBrevityWithLagAndRelaxesSlowly(t *testing.T) {
	bus := newMemoryBus()
	conductor := worker.NewConductor(worker.ConductorOptions{CondenseLag: time.Minute, SummarizeTurns: 100, BrevityLag: 3 * time.Second, BrevityFullLag: 7 * time.Second, MinBrevity: 0.5})
	runStages(t, bus, conductor)
	for index, lag := range []float64{2, 5, 5.2, 9, 1} {
		publishTelemetry(t, bus, uint64(index), qol.Telemetry{Stage: "tts", QueuedSequences: []uint64{uint64(index)}, ProjectedLagSeconds: lag})
	}
	publishTelemetry(t, bus, 5, qol.Telemetry{Stage: "tts", ProjectedLagSeconds: 0})
	var ratios []float32
	for _, control := range controls(t, bus) {
		if control.Kind != qol.ControlBrevity {
			t.Fatalf("unexpected control %#v", control)
		}
		ratios = append(ratios, control.TargetRatio)
	}
	if !slices.Equal(ratios, []float32{0.8, 0.7, 0.5}) {
		t.Fatalf("brevity must tighten in steps with lag and wait before relaxing: %v", ratios)
	}
}

func TestTTSSchedulesLatePhrasesFromTheLiveClock(t *testing.T) {
	synth := &synthesizer{}
	options := worker.DefaultSpeechOptions()
	options.Timeline = worker.Timeline{Delay: 500 * time.Millisecond}
	options.Fade = 0
	options.TrimSilence = false
	bus := newAsyncBus()
	runStages(t, bus, worker.NewTTS(synth, options))
	publishTelemetry(t, bus, 0, qol.Telemetry{Stage: "prosody", ConsumedThrough: seconds(4)})
	time.Sleep(20 * time.Millisecond)
	publishTranslation(t, bus, 0, qol.Span{Start: 0, End: seconds(1)}, qol.Translation{Text: "hola."})
	publishTranslation(t, bus, 1, qol.Span{Start: seconds(1), End: seconds(1)}, qol.Translation{Text: " ", Final: true})
	waitForFinal(t, bus)
	silence := 0
	for _, event := range bus.channel(qol.ChannelTTSAudio) {
		audio, err := wire.UnmarshalAudio(event.Payload)
		if err != nil {
			t.Fatal(err)
		}
		if audible := slices.ContainsFunc(evaluation.Samples(audio.Data), func(sample int16) bool { return sample != 0 }); audible {
			break
		}
		silence += len(audio.Data) / 2
	}
	if silence != worker.SynthesisSampleRate*47/10 {
		t.Fatalf("a phrase that is already late must start after the live clock plus first-audio time (4.7 s), got %d samples of silence", silence)
	}
}

func TestStreamingTranslatorTranslatesCompleteSourcePhrases(t *testing.T) {
	llm := &fakeTranslator{}
	bus := newMemoryBus()
	runStages(t, bus, worker.NewStreamingTranslate(llm).CompletePhrases(3*time.Second))
	texts := func() []string {
		var result []string
		for _, translation := range translations(t, bus) {
			if !translation.Final {
				result = append(result, translation.Text)
			}
		}
		return result
	}
	publishEnglish(t, bus, 0, qol.Span{Start: 0, End: seconds(1)}, "so here is the", false)
	if got := texts(); len(got) != 0 || len(llm.kinds()) != 0 {
		t.Fatalf("an unfinished phrase must wait before it is translated: %q", got)
	}
	publishEnglish(t, bus, 1, qol.Span{Start: seconds(1), End: seconds(2)}, "thing.", false)
	publishEnglish(t, bus, 2, qol.Span{Start: seconds(2), End: seconds(3)}, "and then the people", false)
	publishEnglish(t, bus, 3, qol.Span{Start: seconds(3), End: seconds(6)}, "who came", false)
	publishEnglish(t, bus, 4, qol.Span{Start: seconds(6), End: seconds(6)}, " ", true)
	want := []string{"es:so here is the thing.", "es:and then the people who came"}
	if got := texts(); !slices.Equal(got, want) {
		t.Fatalf("complete phrases must be translated whole, and a long one released after the wait: %q", got)
	}
	events := bus.channel(qol.ChannelTranslationText)
	if events[0].Span != (qol.Span{Start: 0, End: seconds(2)}) || len(events[0].Parents) != 2 {
		t.Fatalf("a phrase must cover its source fragments: %#v", events[0])
	}
}

func TestStreamingTranslatorSummarizesPhrasesUnderBrevityAndNeverTwice(t *testing.T) {
	llm := &fakeTranslator{}
	bus := newMemoryBus()
	runStages(t, bus, worker.NewStreamingTranslate(llm).CompletePhrases(3*time.Second))
	publishEnglish(t, bus, 0, qol.Span{Start: 0, End: seconds(1)}, "hello there.", false)
	publishControl(t, bus, 0, qol.Control{Kind: qol.ControlBrevity, TargetRatio: 0.6})
	publishEnglish(t, bus, 1, qol.Span{Start: seconds(1), End: seconds(2)}, "we should all be able to pool together", false)
	publishEnglish(t, bus, 2, qol.Span{Start: seconds(2), End: seconds(3)}, "all of our resources.", false)
	publishEnglish(t, bus, 3, qol.Span{Start: seconds(3), End: seconds(4)}, "amen.", false)
	publishControl(t, bus, 1, qol.Control{Kind: qol.ControlCondense, TargetSequences: []uint64{1}, TargetRatio: 0.5})
	publishControl(t, bus, 2, qol.Control{Kind: qol.ControlBrevity, TargetRatio: 1})
	publishEnglish(t, bus, 4, qol.Span{Start: seconds(4), End: seconds(5)}, "and that is what the church should be doing.", false)
	var texts []string
	for _, translation := range translations(t, bus) {
		texts = append(texts, translation.Text)
	}
	want := []string{"es:hello there.", "breve:we should all be able to pool together all of our resources.", "es:amen.", "es:and that is what the church should be doing."}
	if !slices.Equal(texts, want) {
		t.Fatalf("long phrases must be summarized in their one translation while brevity is on, and never condensed again: %q", texts)
	}
}
