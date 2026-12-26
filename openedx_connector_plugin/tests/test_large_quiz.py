"""Performance budgets at the actual service and Studio adapter boundaries."""
import ast
import hashlib
import json
import re
import sys
from collections import Counter
from contextlib import contextmanager, nullcontext
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import unquote
from uuid import uuid4

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / 'openedx_ai_connector'
COURSE = 'course-v1:FPL+ABC+2027'


def test_component_batch_uses_exact_ids_and_current_published_version(monkeypatch):
    spec = spec_from_file_location('release_batch', PLUGIN / 'release_batch.py')
    batch = module_from_spec(spec)
    spec.loader.exec_module(batch)
    library = 'lib:FPL:math'
    prefix = 'lb:FPL:math:problem:'
    ids = [prefix + 'ai-' + str(uuid4()) for _ in range(3)]
    version = NS(version_num=2)
    current = NS(draft=version, published=version, has_unpublished_changes=False)
    pending = NS(draft=version, published=NS(version_num=1), has_unpublished_changes=True)

    def select(**kwargs):
        assert kwargs['component_code__in'] == [key[len(prefix):] for key in ids]
        return [NS(key=ids[2], versioning=pending), NS(key=ids[0], versioning=current)]

    def components(locator, *, block_types):
        assert locator == library
        assert block_types == ['problem']
        return NS(filter=select)

    root = 'openedx.core.djangoapps.content_libraries.api.'
    monkeypatch.setitem(sys.modules, root + 'blocks', NS(get_library_components=components))
    monkeypatch.setitem(sys.modules, root + 'libraries', NS(library_component_usage_key=lambda _, obj: obj.key))
    assert batch.batch_supported()
    rows = batch.verify_batch(library, ids)['results']
    assert [row['problem_id'] for row in rows] == ids
    assert [row['status'] for row in rows] == ['verified', 'problem_missing', 'published_with_pending_changes']
    assert rows[0]['published']
    assert not rows[0]['has_unpublished_changes']
    assert rows[1]['problem_exists'] is False
    assert rows[2]['has_unpublished_changes']
    for invalid in [[], ids * 2, [ids[0].replace('math', 'other')], ['wrong']]:
        with pytest.raises(ValueError, match='Invalid or duplicate'):
            batch.verify_batch(library, invalid)


def studio_functions():
    # Exercise the real plugin code with an in-memory store, without importing
    # Django/Open edX in the backend image.
    path = PLUGIN / 'studio.py'
    names = {
        '_safe_str', '_clean_usage_key', '_block_type', '_block_id', '_display_name', '_parent_id',
        '_children_locations', '_field_value', '_block_field_snapshot', '_upstream_belongs_to_library',
        '_expected_library_component_refs', '_verify_native_itembank_block', '_bank_bulk_operations',
        '_read_studio_blocks', 'insert_problem_banks', '_native_add_library_problem_to_itembank',
    }
    functions = [fn for fn in ast.parse(path.read_text()).body if isinstance(fn, ast.FunctionDef) and fn.name in names]
    for fn in functions:
        fn.decorator_list = []
    namespace = dict(json=json, unquote=unquote, Counter=Counter, nullcontext=nullcontext, re=re,
                     _env_bool=lambda name, default: default, _json_response=lambda result, **kw: result,
                     _require_connector_write=lambda request: None, _request_publish_user=lambda request: NS(id=1))
    code = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0),
                            *functions], type_ignores=[])
    exec(compile(ast.fix_missing_locations(code), str(path), 'exec'), namespace)
    return namespace


def test_quiz_outline_skips_2400_problems_and_all_media():
    ns = studio_functions()
    reads = []
    chapters = [f'c{i}' for i in range(12)]
    course = NS(location='root', category='course', display_name='Course', children=chapters)
    nodes = {key: NS(location=key, category='chapter', display_name=key, children=list(range(200))) for key in chapters}
    nodes['root'] = course
    store = NS(get_course=lambda key: course)
    ns.update(_load_openedx_modules=lambda: (NS(from_string=str), lambda: store),
              _as_draft_key=str, _normalize_course_id=str,
              _get_item_best_effort=lambda _, key: reads.append(key) or nodes[key])
    rows, _ = ns['_read_studio_blocks'](NS(GET={'quiz_outline': '1'}), COURSE)
    assert reads == ['root', *chapters]
    assert [row['block_id'] for row in rows] == reads
    assert not any('assets' in row or 'content' in row for row in rows)


def bank_fixture(existing_count):
    ns = studio_functions()
    refs = [f'lb:FPL:l1:problem:p{i}' for i in range(100)]
    bank = NS(category='itembank', location=NS(course_key=COURSE), children=[], max_count=10)
    unit = NS(category='vertical', children=[bank.location])
    bank.display_name = 'bank'
    children, reads, batches = {}, [], []

    @contextmanager
    def bulk(key):
        assert key == COURSE
        batches.append(0)
        yield

    def add(**kwargs):
        k = f'p{len(children)}'
        item = NS(location=k, parent=str(bank.location), category='problem', data='<problem/>',
                  upstream_version=1, upstream=refs[len(children)])
        children[k] = item
        bank.children.append(k)
        return item

    for _ in range(existing_count):
        add()

    def read(store, key):
        if key == bank.location:
            return bank
        reads.append(key)
        return children[key]

    def sync(item, request, store):
        batches[-1] += 1
        return []

    store = NS(bulk_operations=bulk)
    ns.update(_load_openedx_modules=lambda: (None, lambda: store),
              _load_native_itembank_handlers=lambda: (None, add, sync, None),
              _resolve_modulestore_parent=lambda *args: unit, _request_as_publish_user=lambda *a: None,
              _get_item_best_effort=read, _require_clean_static_file_notices=lambda *a: None,
              _verify_core_synced_static_assets=lambda *a: {}, _to_jsonable=lambda x: x,
              _native_create_or_reuse_itembank=lambda *a: (bank, False, []),
              _problem_bank_payload=lambda *a, **kw: kw['verification'],
              _exception_detail=lambda exc, phase: {'message': str(exc)}, _message_from_exception=lambda exc, _: str(exc),
              _connector_error=lambda msg, **kw: pytest.fail(msg))
    slot = {'library_key': 'lib:FPL:l1', 'openedx_problem_ids': refs, 'pick_count': 10}
    receipts = {}
    ns.update(cache=NS(get=receipts.get, set=lambda k, v, timeout: receipts.update({k: v})),
              hashlib=hashlib, _problem_bank_slot_display_name=lambda slot: 'bank',
              _cleanup_legacy_ai_randomized_blocks=lambda *args: [])
    return ns, slot, reads, batches, bank


@pytest.mark.parametrize('existing_count', [0, 50, 100])
def test_itembank_reads_scale_linearly_and_every_child_is_verified(existing_count):
    ns, slot, reads, batches, _ = bank_fixture(existing_count)
    body = {'unit_node_id': 'unit', 'slots': [slot], 'metadata': {'cleanup_legacy_ai_randomized_blocks': False}}
    result = ns['insert_problem_banks'](NS(body=json.dumps(body).encode(), method='POST'), COURSE)
    assert result['ok']
    assert result['problem_bank_blocks'][0]['selection_verified']
    assert result['course_local_problem_children_created'] == 100 - existing_count
    assert len(reads) == 200 + 2 * existing_count
    assert sum(batches) == 100
    assert max(batches) == 5


def test_media_import_resolves_library_and_stops_on_concurrent_create(monkeypatch):
    path = PLUGIN / 'media_publish.py'
    fn = next(node for node in ast.parse(path.read_text()).body if isinstance(node, ast.FunctionDef)
              and node.name == '_import_problem_olx_with_media')
    calls = []

    class LibraryBlockAlreadyExists(Exception):
        pass

    def create(locator, kind, code, **kw):
        calls.append(('create', locator, kind, code))
        raise LibraryBlockAlreadyExists()

    def forbidden(*args, **kwargs):
        pytest.fail('Concurrent writer must never be overwritten')

    library = 'lib:FPL:l1'
    question_id = str(uuid4())
    root = 'openedx.core.djangoapps.content_libraries.api.'
    monkeypatch.setitem(sys.modules, root + 'exceptions', NS(LibraryBlockAlreadyExists=LibraryBlockAlreadyExists))
    monkeypatch.setitem(sys.modules, root + 'blocks', NS(create_library_block=create, set_library_block_olx=forbidden,
                                                       publish_component_changes=forbidden))
    monkeypatch.setitem(sys.modules, root + 'libraries', NS(get_library=lambda key: calls.append(('get', key))))
    studio = NS(_tag_value_from_metadata=lambda *a: [], _v2_library_key_string=lambda *a: library,
                _library_locator=str, _canonicalize_existing_library_key=lambda obj, key: key,
                _request_publish_user=lambda req: NS(id=1), _safe_slug=lambda s, **kw: s,
                _usage_key_string=lambda *args: ':'.join(args), _usage_locator=forbidden)
    namespace = dict(studio=studio, _decode_assets=lambda *a: [], _upload_assets=forbidden)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), 'exec'), namespace)
    with pytest.raises(RuntimeError, match='already exists'):
        namespace[fn.name](request=NS(), course_id=COURSE, library_key=library, display_name='Question',
                           olx='<problem/>', metadata={'question_id': question_id, 'release_create_only': True})
    assert calls == [('get', library), ('create', library, 'problem', 'ai-' + question_id)]


def test_disable_studio_bulk_scope():
    namespace = studio_functions()
    namespace['_env_bool'] = lambda name, default: False
    store = NS(bulk_operations=lambda key: pytest.fail('Unexpected bulk write'))
    bank = NS(location=NS(course_key=COURSE))
    with namespace['_bank_bulk_operations'](store, bank):
        pass


@pytest.mark.parametrize('existing', [0, 47, 100])
def test_chunked_writes_use_one_bank_and_verify_only_at_completion(existing):
    ns, slot, reads, batches, bank = bank_fixture(existing)

    def call(data):
        request = NS(body=json.dumps(dict(data, unit_node_id='unit')).encode(), method='POST')
        return ns['insert_problem_banks'](request, COURSE)

    cursor = {}
    for n in range(5, 101, 5):
        result = call({'quiz_chunk_slots': [slot], 'quiz_cursor': cursor})
        assert call({'quiz_receipt': result['receipt']}) == result
        assert len(bank.children) == max(existing, n)
        assert sum(batches) == n
        if n < 100:
            assert 'problem_bank_blocks' not in result
            cursor = result['cursor']
            assert cursor['next_offset'] == n
    assert result['problem_bank_blocks'][0]['selection_verified']
    assert len(reads) == 200 + 2 * existing


def test_chunk_rejects_bank_changed_between_requests():
    ns, slot, _, batches, bank = bank_fixture(0)
    body = {'unit_node_id': 'unit', 'quiz_chunk_slots': [slot]}
    reply = ns['insert_problem_banks'](NS(body=json.dumps(body).encode(), method='POST'), COURSE)
    body['quiz_cursor'] = reply['cursor']
    bank.children.pop()
    ns['_connector_error'] = lambda msg, **kw: {'ok': False, 'status': kw['status']}
    assert ns['insert_problem_banks'](NS(body=json.dumps(body).encode(), method='POST'), COURSE)['status'] == 400
    assert sum(batches) == 5
