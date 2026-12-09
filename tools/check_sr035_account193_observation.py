"""Offline observer guard regression: no container replacement or business state writes."""
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

root=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('observer',root/'scripts/observe-sr035-account193-handover.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
for mode in ('blocked','no_gate','wrong_nonce','wrong_candidate','wrong_rollback','drift'):
    with tempfile.TemporaryDirectory() as tmp:
        folder=Path(tmp); real_open=open
        if mode not in ('no_gate',):
            (folder/'gate.json').write_text(json.dumps({'nonce':'wrong' if mode=='wrong_nonce' else 'a'*32,'decision':'blocked'}))
        calls=[]
        def baseline():
            calls.append('baseline')
            return ['changed' if mode=='drift' and len(calls)>1 else 'original']
        def inspect(kind,target,template):
            assert kind==['image','inspect']
            if target==m.preload.TARGET:
                return ['wrong' if mode=='wrong_candidate' else 'sha256:a42ea080d729f086332ed073167b1ca87b278a7facc4a99538b566567db6c9cd',m.preload.SOURCE,'amd64']
            assert target==m.preload.ROLLBACK
            return 'wrong' if mode=='wrong_rollback' else m.preload.BASE_ID
        with patch.object(m,'open',lambda *a,**k: real_open(folder/'lock','a'),create=True),patch.object(m.fcntl,'flock'), \
             patch.object(m.preload,'baseline',baseline),patch.object(m.preload,'inspect',inspect), \
             patch.object(m.uuid,'uuid4',return_value=SimpleNamespace(hex='a'*32)):
            try:
                r=m.observe(folder,wait_seconds=0 if mode=='no_gate' else 1)
                assert mode in ('blocked','no_gate'),mode
                assert r['decision']=='blocked' and r['cutover_executed'] is False and r['running_container_unchanged']
                if mode=='no_gate': assert r['gate'] is None
            except m.preload.Refusal:
                assert mode not in ('blocked','no_gate'),mode
text=(root/'scripts/observe-sr035-account193-handover.py').read_text()
assert 'subprocess' not in text and 'compose(' not in text and 'docker(' not in text
print('PASS six isolated lock-observation guards; blocked/missing receipt never switches runtime')
