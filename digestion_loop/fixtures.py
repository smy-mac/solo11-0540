"""Built-in synthetic scenarios and request sequences."""
from pathlib import Path

from .inputs import Rejected, read

ROOT = Path(__file__).resolve().parent.parent / 'fixtures'
DEMOS = (
    ('acid', 'acid-control'),
    ('media', 'media-control'),
    ('thermal', 'thermal-control'),
)


def fixture(name):
    choices = {path.stem: path for path in ROOT.glob('*.json')}
    if name not in choices:
        raise Rejected('unknown_fixture')
    return read(choices[name])


def demo(store):
    groups = []
    for routes in DEMOS:
        results = {}
        for name in routes:
            example = fixture(name)
            store.load(example['seed'])
            results[name] = [store.step('run', request) for request in example['requests']]
        groups.append(results)
    return {'groups': groups}
