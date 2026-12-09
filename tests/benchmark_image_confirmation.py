"""Repeatable confirmation/undo benchmark using disposable generated photos only."""
import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image
from app import config, image_tool as images


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--label', required=True)
    parser.add_argument('--workers', type=int, choices=[1,2], default=2)
    parser.add_argument('--photos', type=int, default=6)
    parser.add_argument('--repeats', type=int, default=3)
    args = parser.parse_args()
    samples = []
    Path('.testdata').mkdir(exist_ok=True)
    for repeat in range(args.repeats):
        with tempfile.TemporaryDirectory(dir='.testdata') as directory:
            base = Path(directory).resolve()
            root = base / 'photos'
            root.mkdir()
            for i in range(args.photos):
                Image.effect_noise((1200, 800), 50).convert('RGB').save(root / f'IMG_{i:04}.jpg', quality=95)
            before_hashes = {p.name: images.file_hash(p) for p in root.iterdir()}
            with patch.object(config, 'SETTINGS_FILE', base / 'settings.json'), patch.object(images, 'DB_FILE', base / 'index.sqlite3'):
                config.save_settings({'image_root': str(root), 'image_confirm_workers':args.workers})
                plan = images.plan(root, list(before_hashes), pattern='first_seq', sort='manual', interval=1, _smart_names=True)
                job = images.new_job(root, 'organize')
                start = time.perf_counter()
                images.execute(root, plan, job)
                elapsed = time.perf_counter() - start
                for item in plan['items']:
                    assert images.metadata(root / item['destination'])['date'] == item['sort_time']
                images.undo(root, images.get_record(plan['id'], root), images.new_job(root, 'undo'))
                assert before_hashes == {p.name: images.file_hash(p) for p in root.iterdir() if p.is_file()}
                samples.append(round(elapsed, 4))
                print(args.label, repeat, elapsed, flush=True)
    output = Path('.workbuddy/analysis/confirmation-performance-20261207')
    output.mkdir(parents=True, exist_ok=True)
    import statistics
    (output / f'{args.label}.json').write_text(json.dumps({'photos': args.photos, 'workers':args.workers, 'seconds': samples, 'median': statistics.median(samples)}, indent=2))


if __name__ == '__main__':
    main()
