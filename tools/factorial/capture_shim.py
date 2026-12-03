"""Run the staged CosyVoice processor, tapping its existing protobuf reader."""
import json
import os
from pathlib import Path
import runpy
import sys
import time


def recording(reader, output, start_file):
    from google.protobuf.json_format import MessageToDict

    def tapped(stream):
        base = None
        for request in reader(stream):
            now = time.monotonic_ns()
            if base is None:
                base = int(start_file.read_text())
            if now < base:
                raise RuntimeError('TTS input before source start')
            fields = MessageToDict(request, preserving_proto_field_name=True)
            # Proto3 omits default scalars (including closed/flush requests).
            fields['open'] = request.open
            output.write(json.dumps({'at': (now - base) / 1e9, 'request': fields},
                                    separators=(',', ':')) + '\n')
            output.flush()  # persist before the graph can receive an answer
            yield request
    return tapped


if __name__ == '__main__':
    processors = Path(os.environ['FACTORIAL_PROCESSORS'])
    sys.path.insert(0, str(processors))
    import qol_processor

    partial = os.environ['FACTORIAL_PARTIAL']
    try:
        with open(partial, 'x', encoding='utf8') as out:
            qol_processor.read_synthesis_requests = recording(
                qol_processor.read_synthesis_requests, out, Path(os.environ['FACTORIAL_START']))
            runpy.run_path(str(processors / 'tts_cosyvoice.py'), run_name='__main__')
    except Exception:
        # The TTS stage logs per-request failures and can still emit its final
        # event. A broken tap or processor restart must invalidate the fixture.
        Path(partial + '.failed').touch()
        raise
