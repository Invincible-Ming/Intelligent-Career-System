"""Compare existing three-container Milvus with an isolated embedded/local clone.

Read/export existing vectors, never embed again or change backend/.env. Original
load states are restored; all experiment services are stopped on exit.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)

import httpx
import numpy as np
from pymilvus import MilvusClient

from app.core.config import settings
from app.services.milvus_service import MilvusService

ORIGINAL = ['milvus-standalone', 'career-milvus-etcd', 'career-milvus-minio']
CLONE = 'career-milvus-embedded-benchmark'
COLLECTION = settings.MILVUS_COLLECTION
DOCKER = shutil.which('docker')


def docker(*args):
    # Absolute executable + close_fds=False selects posix_spawn on macOS,
    # avoiding fork inside gRPC's active polling threads. FDs are CLOEXEC.
    return subprocess.check_output([DOCKER, *args], text=True, close_fds=False).strip()


def wait_health(port):
    started = time.monotonic()
    with httpx.Client(trust_env=False, timeout=2) as client:
        while time.monotonic() - started < 180:
            try:
                if client.get(f'http://127.0.0.1:{port}/healthz').status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(1)
    raise TimeoutError(f'Milvus port {port} not ready')


def memory(names):
    lines = docker('stats', '--no-stream', '--format', '{{json .}}', *names).splitlines()
    units = {'B': 1, 'KiB': 1024, 'MiB': 1024**2, 'GiB': 1024**3}
    values = {}
    for line in lines:
        item = json.loads(line)
        match = re.match(r'([\d.]+)([A-Za-z]+)', item['MemUsage'])
        values[item['Name']] = float(match[1]) * units[match[2]] / 2**20
    if set(values) != set(names):
        raise RuntimeError('Missing container memory statistics')
    return {'per_container_mib': values, 'total_mib': sum(values.values())}


def export(client):
    iterator = client.query_iterator(COLLECTION, batch_size=128,
                                     output_fields=['chunk_id', 'document_id', 'owner_id', 'document_type', 'content', 'vector'],
                                     consistency_level='Strong')
    metadata, vectors = [], []
    try:
        while True:
            rows = iterator.next()
            if not rows:
                break
            for row in rows:
                vectors.append(np.asarray(row.pop('vector'), dtype=np.float32))
                metadata.append(dict(row))
    finally:
        iterator.close()
    order = sorted(range(len(metadata)), key=lambda i: metadata[i]['chunk_id'])
    return [metadata[i] for i in order], np.stack([vectors[i] for i in order])


def digest(metadata, vectors):
    return hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False).encode()
                          + vectors.astype('<f4').tobytes()).hexdigest()


def search(client, row, vector):
    return client.search(COLLECTION, data=[vector.tolist()], anns_field='vector',
                         consistency_level='Strong', filter=f'owner_id == "{row["owner_id"]}"', limit=5,
                         output_fields=['document_id', 'owner_id'],
                         search_params={'metric_type': 'COSINE', 'params': {'ef': 64}})[0]


def measure(label, client, names, rows, vectors, duration):
    indices = np.linspace(0, len(rows)-1, 20, dtype=int)
    results = []
    for i in indices:
        hits = search(client, rows[i], vectors[i])
        assert all(h['entity']['owner_id'] == rows[i]['owner_id'] for h in hits)
        results.append([h['chunk_id'] for h in hits])
    # Settle background initialization before measuring a loaded, idle system.
    time.sleep(3)
    idle = [memory(names) for _ in range(5)]
    print(label, 'idle MiB', round(statistics.median(r['total_mib'] for r in idle), 2), flush=True)
    samples, latencies = [], []
    deadline, next_sample, index = time.monotonic()+duration, 0.0, 0
    while time.monotonic() < deadline:
        if time.monotonic() >= next_sample:
            samples.append(memory(names))
            next_sample = time.monotonic()+1
        i = indices[index % len(indices)]
        started = time.perf_counter()
        search(client, rows[i], vectors[i])
        latencies.append((time.perf_counter()-started)*1000)
        index += 1
        time.sleep(.02)
    result = {'layout': label, 'idle_median_mib': statistics.median(r['total_mib'] for r in idle),
              'search_sampled_peak_mib': max(r['total_mib'] for r in samples),
              'idle_samples': idle, 'search_samples': samples, 'query_count': len(latencies),
              'search_median_ms': statistics.median(latencies),
              'search_p95_ms': sorted(latencies)[int(.95*(len(latencies)-1))],
              'top5_ids': results}
    print(label, 'search peak MiB', round(result['search_sampled_peak_mib'],2), flush=True)
    return result


def run(args):
    out = Path(args.output).resolve()
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    clone_exists = subprocess.run([DOCKER, 'inspect', CLONE], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=False).returncode == 0
    if clone_exists and not args.reuse_clone:
        raise RuntimeError('Benchmark clone already exists; choose a new experiment name or inspect it first')
    source = clone = None
    original_states = {}
    try:
        docker('start', 'career-milvus-etcd', 'career-milvus-minio', 'milvus-standalone')
        wait_health(9091)
        source = MilvusClient(uri=settings.MILVUS_URI, token=settings.MILVUS_TOKEN)
        for name in source.list_collections():
            state = source.get_load_state(name)['state']
            original_states[name] = getattr(state, 'name', str(state))
        state_file = out/'initial_load_states.json'
        if state_file.exists():
            original_states = json.loads(state_file.read_text())
        else:
            state_file.write_text(json.dumps(original_states))
        source.load_collection(COLLECTION)
        metadata, vectors = export(source)
        if not len(metadata):
            raise RuntimeError('No vectors to benchmark')
        print('exported',len(metadata),'vectors, documents',len({r['document_id'] for r in metadata}),flush=True)
        np.save(out/'vectors.npy',vectors,allow_pickle=False)
        (out/'records.json').write_text(json.dumps(metadata,ensure_ascii=False))
        expected = digest(metadata, vectors)
        index_info = [source.describe_index(COLLECTION, name) for name in source.list_indexes(COLLECTION)]
        for name in original_states:
            if name != COLLECTION:
                source.release_collection(name)
        baseline = measure('three_containers',source,ORIGINAL,metadata,vectors,args.duration)
        (out/'three_containers.json').write_text(json.dumps(baseline,ensure_ascii=False,indent=2))
        # Restore any formerly loaded backup collections before shutting down originals.
        for name,state in original_states.items():
            if state in ('Loaded', 'Loading'):
                source.load_collection(name)
            elif name == COLLECTION:
                source.release_collection(name)
        source.close()
        source = None
        docker('stop',*ORIGINAL)
        print('original containers stopped, starting isolated single-container clone',flush=True)
        image = json.loads(docker('inspect','milvus-standalone'))[0]['Image']
        volume = 'career_milvus_embed_benchmark_' + str(int(time.time()))
        (out/'embedEtcd.yaml').write_text('listen-client-urls: http://0.0.0.0:2379\nadvertise-client-urls: http://0.0.0.0:2379\nquota-backend-bytes: 4294967296\nauto-compaction-mode: revision\nauto-compaction-retention: "1000"\n')
        (out/'user.yaml').write_text('# Same Milvus 2.5.14 defaults, embedded metadata and local storage.\n')
        if not clone_exists:
            docker('volume','create',volume)
            docker('create','--name',CLONE,'--platform','linux/amd64','--security-opt','seccomp:unconfined',
               '-e','ETCD_USE_EMBED=true','-e','ETCD_DATA_DIR=/var/lib/milvus/etcd',
               '-e','ETCD_CONFIG_PATH=/milvus/configs/embedEtcd.yaml','-e','COMMON_STORAGETYPE=local',
               '-e','MQ_TYPE=rocksmq','-v',volume+':/var/lib/milvus',
               '-v',str(out/'embedEtcd.yaml')+':/milvus/configs/embedEtcd.yaml:ro',
               '-v',str(out/'user.yaml')+':/milvus/configs/user.yaml:ro',
                   '-p','127.0.0.1:19531:19530','-p','127.0.0.1:9092:9091',image,'milvus','run','standalone')
        else:
            details = json.loads(docker('inspect',CLONE))[0]
            if details['Image'] != image:
                raise RuntimeError('Clone image mismatch')
            volume = next(m['Name'] for m in details['Mounts'] if m['Destination']=='/var/lib/milvus')
        docker('start',CLONE)
        wait_health(9092)
        clone = MilvusClient(uri='http://127.0.0.1:19531')
        service = MilvusService()
        service.client = clone
        if not clone_exists:
            service._create_collection()
            for start in range(0,len(metadata),128):
                rows = [dict(row, vector=vector.tolist()) for row,vector in zip(metadata[start:start+128],vectors[start:start+128],strict=True)]
                clone.insert(COLLECTION,rows)
            clone.flush(COLLECTION)
        clone.load_collection(COLLECTION)
        actual_meta, actual_vec = export(clone)
        if digest(actual_meta,actual_vec) != expected:
            raise RuntimeError('Clone content/vector checksum mismatch')
        print('clone checksum verified',flush=True)
        single = measure('single_container',clone,[CLONE],metadata,vectors,args.duration)
        agreement = statistics.mean(a==b for a,b in zip(baseline['top5_ids'],single['top5_ids'],strict=True))
        report = {'date':'2026-11-04','image':image,'collection':COLLECTION,'vectors':len(metadata),
                  'documents':len({r['document_id'] for r in metadata}),'dimension':vectors.shape[1],
                  'checksum':expected,'checksum_equal':True,'index_parameters':index_info,
                  'original_load_states':original_states,'three_containers':baseline,'single_container':single,
                  'top5_order_agreement':agreement,'clone_container':CLONE,'clone_volume':volume,
                  'idle_saved_mib':baseline['idle_median_mib']-single['idle_median_mib'],
                  'search_peak_saved_mib':baseline['search_sampled_peak_mib']-single['search_sampled_peak_mib'],
                  'notes':['Sequential runs, same Milvus image/architecture/data/schema/index type and parameters',
                           'Only active collection loaded; original load states restored',
                           'Docker stats working memory excludes inactive file cache; not host macOS footprint',
                           'Memory measured after load/build/warmup, not peak during import or startup',
                           '20 corpus-vector probes with owner filtering; not labelled RAG accuracy',
                           'No cloud API calls, no re-embedding, no production configuration changes']}
        (out/'comparison.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
        print(json.dumps({k:v for k,v in report.items() if k not in ['three_containers','single_container','index_parameters']},ensure_ascii=False,indent=2),flush=True)
    finally:
        if source is not None:
            for name,state in original_states.items():
                if state in ('Loaded', 'Loading'):
                    source.load_collection(name)
                elif name == COLLECTION:
                    source.release_collection(name)
            source.close()
        if clone is not None:
            clone.close()
        subprocess.run([DOCKER,'stop',*ORIGINAL],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=False)
        subprocess.run([DOCKER,'stop',CLONE],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=False)


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',default=str(ROOT/'deploy/.local/milvus_ab/comparison_20261104'))
    parser.add_argument('--duration',type=float,default=20)
    parser.add_argument('--reuse-clone',action='store_true',help='Reuse a prior clone only after exact checksum verification')
    run(parser.parse_args())
