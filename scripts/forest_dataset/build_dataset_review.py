#!/usr/bin/env python3
"""Build an offline browser from the existing quick audit and selected frames.

All rendered inputs are read-only. The default output lives beside the CPFS
audit reports. This is a visual review, not another exhaustive geometry audit.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

sys.dont_write_bytecode = True
os.environ['OPENCV_IO_ENABLE_OPENEXR'] = '1'
import cv2
import numpy as np

PROJECT = Path(__file__).resolve().parents[2]
TEMPLATE = Path(__file__).with_name('dataset_review_template.html')
FRAMES = (0, 12, 24)
DEPTH_RANGE = (0., 180.)
DIFF_RANGE = (0., 30.)


def read_image(path):
    pixels = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if pixels is None or pixels.shape[:2] != (512, 512):
        raise ValueError('Cannot read native 512-square image: ' + str(path))
    return pixels


def read_depth(path):
    pixels = read_image(path)
    depth = pixels[..., 0] if pixels.ndim == 3 else pixels
    return depth.astype(np.float32) * .01


def preview(image_bgr, size):
    """Use compact WebP display previews; original files are never rewritten."""
    small = cv2.resize(image_bgr, (size, size), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode('.webp', small, [cv2.IMWRITE_WEBP_QUALITY, 86])
    if not ok:
        raise ValueError('WebP preview encoding failed')
    return 'data:image/webp;base64,' + base64.b64encode(encoded).decode('ascii')


def depth_map(depth_m, size):
    """Pack native half-depth bits into lossless RGB PNG for browser recoloring.

    RGB channels carry high byte, low byte, zero. There is no alpha channel:
    browser alpha premultiplication would corrupt packed values. Nearest
    sampling preserves surfaces at occlusion boundaries. Values use the
    original EXR's float16 centimeters; this does not normalize source data.
    """
    small = cv2.resize(depth_m, (size, size), interpolation=cv2.INTER_NEAREST)
    bits = (small.astype(np.float64) * 100).astype('<f2').view('<u2')
    packed_bgr = np.zeros((size, size, 3), dtype=np.uint8)
    packed_bgr[..., 2] = bits >> 8
    packed_bgr[..., 1] = bits & 255
    ok, encoded = cv2.imencode('.png', packed_bgr, [cv2.IMWRITE_PNG_COMPRESSION, 6])
    if not ok:
        raise ValueError('Lossless depth preview encoding failed')
    return {'png': 'data:image/png;base64,' + base64.b64encode(encoded).decode('ascii'),
            'width': size, 'height': size, 'encoding': 'float16-cm-rg8'}


def point_cloud(depth, image_bgr, matrix, intrinsics, target, stride):
    yy, xx = np.mgrid[0:depth.shape[0]:stride, 0:depth.shape[1]:stride]
    z = depth[yy, xx].ravel().astype(np.float64)
    valid = np.isfinite(z) & (z > 0)
    k = intrinsics
    rays = np.column_stack(((xx.ravel() + .5 - k[0, 2]) / k[0, 0],
                            (yy.ravel() + .5 - k[1, 2]) / k[1, 1],
                            np.ones(z.size)))
    positions = (rays[valid] * z[valid, None]) @ matrix[:3, :3].T + matrix[:3, 3] - target
    colors = image_bgr[yy, xx, :3][..., ::-1].reshape(-1, 3)[valid]
    return {'xyz': np.round(positions, 3).ravel().tolist(), 'rgb': colors.ravel().tolist()}


def numeric_stats(record):
    values = record['depth_m']
    return {key + '_m': values[key] for key in ('min', 'p01', 'median', 'p99', 'max')}


def build_sample(selection, dataset, maps, sample_stats, preview_size, stride):
    sample = dict(selection)
    sample['id'] = sample.pop('sequence_id')
    base = dataset / sample['split'] / sample['trajectory']
    gt = base / (sample['prefix'] + '_GT')
    occ = base / (sample['prefix'] + '_occ')
    payload = json.loads((gt / 'pose/transforms.json').read_text())
    if payload['coordinate_convention'] != 'opencv_c2w' or payload['translation_units'] != 'm':
        raise ValueError('Unsupported camera coordinates: ' + str(gt))
    poses = np.asarray([frame['transform_matrix'] for frame in payload['frames']], dtype=np.float64)
    if poses.shape != (25, 4, 4):
        raise ValueError('Expected all 25 camera poses: ' + str(gt))
    k = np.asarray(payload['intrinsics'], dtype=np.float64)
    target_ue = np.asarray(maps[sample['map']]['targets'][sample['target']]['transform']['location'])
    # The exported world axes are UE (X,-Y,Z); translations and points use m.
    target = target_ue * np.array([.01, -.01, .01])
    sample.update(base_gt=str(gt), base_occ=str(occ),
        fbx_path=str(dataset / sample['split'] / 'Exported_FBX' / sample['trajectory'] / (sample['prefix'] + '.fbx')),
        target_world=np.round(target, 6).tolist(),
        intrinsics={'fx': float(k[0, 0]), 'fy': float(k[1, 1]), 'cx': float(k[0, 2]),
                    'cy': float(k[1, 2]), 'width': payload['w'], 'height': payload['h']},
        cameras=[{'frame': index, 'position': np.round(matrix[:3, 3] - target, 5).tolist(),
                  'forward': np.round(matrix[:3, 2], 7).tolist(),
                  'up': np.round(-matrix[:3, 1], 7).tolist()}
                 for index, matrix in enumerate(poses)],
        depth_range=list(DEPTH_RANGE), diff_range=list(DIFF_RANGE), frames={})
    for frame in FRAMES:
        rgbs, depths = {}, {}
        for suffix, directory in [('GT', gt), ('occ', occ)]:
            rgb = read_image(directory / ('rgb/{:04d}.png'.format(frame)))
            if rgb.ndim != 3 or rgb.shape[2] not in (3, 4):
                raise ValueError('Unsupported RGB channel shape: ' + str(directory))
            rgbs[suffix] = rgb[..., :3]
            depths[suffix] = read_depth(directory / ('depth/{:04d}.exr'.format(frame)))
        difference = np.maximum(depths['GT'] - depths['occ'], 0)
        valid = np.isfinite(depths['GT']) & np.isfinite(depths['occ'])
        difference[~valid] = np.nan
        stats = sample_stats[(sample['id'], frame)]
        sample['frames'][str(frame)] = {
            'gt_rgb': preview(rgbs['GT'], preview_size), 'occ_rgb': preview(rgbs['occ'], preview_size),
            'depth_maps': {suffix: depth_map(depths[suffix], preview_size) for suffix in ('GT', 'occ')},
            'stats': {'GT': numeric_stats(stats['files']['GT']), 'occ': numeric_stats(stats['files']['occ']),
                      'diff': {'max_positive_m': float(np.nanmax(difference))}},
            'cloud': point_cloud(depths['GT'], rgbs['GT'], poses[frame], k, target, stride)}
    return sample


def build(args):
    started = time.monotonic()
    cv2.setNumThreads(1)
    audit = args.audit_dir.resolve()
    presence = json.loads((audit / 'quick_presence_report.json').read_text())
    depth = json.loads((audit / 'depth_sample_report.json').read_text())
    selections = json.loads((audit / 'depth_sample_selection.json').read_text())
    sample_stats = {}
    for line in (audit / 'depth_sample_results.jsonl').read_text().splitlines():
        record = json.loads(line)
        sample_stats[(record['sequence_id'], record['frame'])] = record
    manifest = json.loads((args.project / 'Config/Dataset/dataset_manifest.json').read_text())
    maps = {record['map'].rsplit('/', 1)[-1]: record for record in manifest['maps']}
    dataset = Path(presence['dataset_root'])
    summary = {}
    for split, counts in presence['splits'].items():
        summary[split] = {'sequences': counts['expected_sequences'], 'rgb': counts['rgb_entries'],
                          'depth': counts['depth_entries'], 'camera_json': counts['pose_entries'],
                          'fbx': counts['fbx_entries']}
    summary['totals'] = {key: sum(summary[split][key] for split in ('train', 'test'))
                         for key in summary['train']}
    samples = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(build_sample, selection, dataset, maps, sample_stats,
                               args.preview_size, args.point_stride) for selection in selections]
        for future in as_completed(futures):
            samples.append(future.result())
            if len(samples) % 20 == 0 or len(samples) == len(selections):
                print('PREVIEW {}/{} {:.1f}s'.format(len(samples), len(selections), time.monotonic() - started), flush=True)
    samples.sort(key=lambda sample: (sample['split'], sample['map'], sample['trajectory']))
    source_run = Path(presence['project']) / 'Saved/RenderRuns/root_cause_20261020_235808/production_fresh_preparation/execution'
    data = {'meta': {'generated_utc': datetime.now(timezone.utc).isoformat(),
                    'dataset_root': str(dataset), 'source_run': str(source_run),
                    'selected_sequences': len(samples), 'scene_count': len({s['map'] for s in samples}),
                    'frames': list(FRAMES), 'preview_size': args.preview_size, 'point_stride': args.point_stride,
                    'turbo_rgb': cv2.applyColorMap(np.arange(256, dtype=np.uint8).reshape(256, 1),
                                                  cv2.COLORMAP_TURBO)[:, 0, ::-1].tolist(),
                    'depth_preview_encoding': 'float16-cm-rg8', 'default_depth_mode': 'log',
                    'default_depth_scope': 'independent',
                    'featured_sample_id': 'seq_0b6e2da97304605f42cf',
                    'old_report_path': str(Path(presence['project']) / 'Saved/GeometryValidation/20261021_054538/index.html')},
            'summary': summary,
            'audit': {'presence_passed': presence['passed'], 'depth_sample_files': depth['audited_exr_files'],
                      'hard_error_files': depth['hard_error_files'],
                      'spike_candidate_files': depth['isolated_spike_candidate_files'],
                      'min_m': min(item['files'][suffix]['depth_m']['min']
                                   for item in sample_stats.values() for suffix in ('GT', 'occ')),
                      'max_m': max(item['files'][suffix]['depth_m']['max']
                                   for item in sample_stats.values() for suffix in ('GT', 'occ')),
                      'presence_report_path': str(audit / 'quick_presence_report.json'),
                      'depth_report_path': str(audit / 'depth_sample_report.json')},
            'samples': samples}
    template = TEMPLATE.read_text()
    if template.count('@@DATA@@') != 1:
        raise ValueError('Template must contain exactly one data placeholder')
    serialized = json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False).replace('<', '\\u003c')
    html = template.replace('@@DATA@@', serialized)
    destination = (args.output or audit / 'review/index.html').resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name('.' + destination.name + '.tmp')
    temporary.write_text(html, encoding='utf-8')
    temporary.replace(destination)
    info = {'path': str(destination), 'bytes': destination.stat().st_size, 'samples': len(samples),
            'camera_poses': sum(len(s['cameras']) for s in samples),
            'rgb_previews': len(samples) * len(FRAMES) * 2, 'depth_previews': len(samples) * len(FRAMES) * 2,
            'depth_preview_encoding': 'float16-cm-rg8', 'default_depth_display': 'log',
            'default_depth_scope': 'independent',
            'point_cloud_points': sum(len(f['cloud']['xyz']) // 3 for s in samples for f in s['frames'].values()),
            'elapsed_seconds': round(time.monotonic() - started, 2),
            'source_images_decoded': len(samples) * len(FRAMES) * 4,
            'scope': 'All inventory counts; visual previews of selected frames only. Existing audits are displayed, not rerun.'}
    destination.with_name('build_summary.json').write_text(json.dumps(info, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(info, ensure_ascii=False, indent=2), flush=True)
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-dir', type=Path, required=True)
    parser.add_argument('--project', type=Path, default=PROJECT)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--preview-size', type=int, default=320)
    parser.add_argument('--point-stride', type=int, default=20)
    args = parser.parse_args()
    if not 1 <= args.workers <= 12 or not 128 <= args.preview_size <= 512 or args.point_stride < 4:
        parser.error('Use 1–12 workers, 128–512 preview pixels and point stride >= 4')
    build(args)


if __name__ == '__main__':
    main()
