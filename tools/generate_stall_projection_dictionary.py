"""Generate static projection allowlists from one fixed deployed Git tree, offline."""
import ast
import builtins
import hashlib
import inspect
import json
from pathlib import Path
import re
import subprocess

SOURCE = '3c41746ba7f08555672cf236d8e9ed164e699d95'
SOURCE_ROOT = Path('/tmp/hi3d-qa.fAhxS1/nexus-lock-reproduction')
MODULES = ('mino_nexus/core/database.py', 'mino_nexus/casework/run_store.py',
           'mino_nexus/casework/execution_resources.py', 'mino_nexus/loop/scout_record_tasks.py',
           'mino_nexus/resources/scout_record_store.py', 'mino_nexus/resources/node_registry.py',
           'mino_nexus/resources/node_store.py', 'mino_nexus/resources/pool_account_store.py',
           'mino_nexus/resources/accounts/lease.py')
TOKEN = re.compile(r'[a-z][a-z0-9_]{0,119}')


def literals(tree, path=''):
    """Only serialized reason codes and explicitly audited producer signatures."""
    def values(expr):
        if isinstance(expr, ast.Constant) and isinstance(expr.value,str) and TOKEN.fullmatch(expr.value):
            yield expr
        elif isinstance(expr, ast.IfExp):
            yield from values(expr.body); yield from values(expr.orelse)
        elif isinstance(expr, ast.BoolOp):
            for item in expr.values:yield from values(item)
    for node in ast.walk(tree):
        candidates = []
        if isinstance(node, ast.Dict):
            candidates += [(v, 'serialized_reason_code') for k,v in zip(node.keys,node.values)
                           if isinstance(k,ast.Constant) and k.value=='reason_code']
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func,ast.Name) else ''
            # ScriptAbort(message, *, reason_code=...) stores only the keyword
            # as self.reason_code; never classify its first message argument.
            if name=='ScriptAbort':
                candidates += [(k.value,'ScriptAbort_reason_code_keyword') for k in node.keywords if k.arg=='reason_code']
            # deny_claim(reason, reason_code='', **detail) persists reason_code
            # or the coarse reason. Only modules with verified imports use it.
            if name=='deny_claim' and path in DENY_MODULES:
                candidates += [(v,'deny_claim_reason_or_code_argument') for v in node.args[:2]]
            if (path=='mino_nexus/api/ws/node.py' and isinstance(node.func,ast.Attribute)
                    and isinstance(node.func.value,ast.Name) and node.func.value.id=='P' and node.func.attr=='Result'):
                candidates += [(k.value,'transport_Result_error_field') for k in node.keywords if k.arg=='error' and getattr(k.value,'lineno',0) in {213,321}]
        # These exact expressions feed deny_claim's code argument immediately
        # below; audited against the immutable source with source hashes.
        if isinstance(node,ast.Assign) and (path,node.lineno) in CLAIM_CODE_EXPRESSIONS:
            candidates.append((node.value,'audited_claim_code_expression'))
        # PermissionError text in this exact transport fence is consumed by
        # ScriptCallback's machine-code extraction; no general raise rule.
        if (path=='mino_nexus/resources/node_registry.py' and isinstance(node,ast.Raise)
                and node.lineno in {418,423} and isinstance(node.exc,ast.Call)):
            candidates += [(v,'audited_callback_fence_machine_exception') for v in node.exc.args[:1]]
        if (path=='mino_nexus/loop/script_callback.py' and isinstance(node,ast.Raise)
                and node.lineno==98 and isinstance(node.exc,ast.Call)):
            candidates += [(v,'audited_callback_rejection_machine_exception') for v in node.exc.args[:1]]
        for expr,kind in candidates:
            for value in values(expr):yield value.value,value.lineno,kind


DENY_MODULES = frozenset({'mino_nexus/resources/resource_claim_tx.py',
                        'mino_nexus/resources/pool_account_store.py',
                        'mino_nexus/resources/accounts/lease.py'})
CLAIM_CODE_EXPRESSIONS = frozenset({('mino_nexus/resources/pool_account_store.py',522),
                                  ('mino_nexus/resources/resource_claim_tx.py',292),
                                  ('mino_nexus/resources/resource_claim_tx.py',295)})


def main():
    paths = subprocess.check_output(['git','ls-tree','-r','--name-only',SOURCE,'mino_nexus'],cwd=SOURCE_ROOT,text=True).splitlines()
    codes = {};locations = {}
    for path in paths:
        if not path.endswith('.py'):continue
        raw = subprocess.check_output(['git','show',SOURCE+':'+path],cwd=SOURCE_ROOT)
        tree = ast.parse(raw)
        for code,line,kind in literals(tree,path):codes.setdefault(code,[]).append({'file':path,'line':line,'kind':kind,'source_sha256':hashlib.sha256(raw).hexdigest()})
        if path in MODULES:
            functions = sorted({n.name for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))})
            locations[path] = functions
    import sqlalchemy.exc
    for module in (builtins,sqlalchemy.exc):
        for name,value in vars(module).items():
            if inspect.isclass(value) and issubclass(value,Exception) and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,119}',name):
                codes.setdefault(name,[]).append({'module':module.__name__,'kind':'public_exception_class'})
    # ScriptAbort is a named exception class, not its message.
    runtime = subprocess.check_output(['git','show',SOURCE+':mino_nexus/loop/script_runtime.py'],cwd=SOURCE_ROOT)
    rt = ast.parse(runtime)
    cls = next(n for n in rt.body if isinstance(n,ast.ClassDef) and n.name=='ScriptAbort')
    codes.setdefault('ScriptAbort',[]).append({'file':'mino_nexus/loop/script_runtime.py','line':cls.lineno,'kind':'explicit_exception_class','source_sha256':hashlib.sha256(runtime).hexdigest()})
    root=Path(__file__).resolve().parents[1];report=root/'scripts/mcp-stall-report.py';text=report.read_text()
    start=text.index('CODES =');end=text.index('# Only known code coordinates',start)
    text=text[:start]+'CODES = frozenset('+repr(tuple(sorted(codes)))+')\n'+text[end:]
    tree=ast.parse(text);node=next(n for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='LOCATIONS' for t in n.targets))
    current=ast.literal_eval(node.value);current.update({k:set(v) for k,v in locations.items()})
    lines=text.splitlines(keepends=True);lines[node.lineno-1:node.end_lineno]=['LOCATIONS = '+repr({k:tuple(sorted(v)) for k,v in sorted(current.items())})+'\n'];report.write_text(''.join(lines))
    compatibility = ['ScriptAbort','account_queue_ahead','account_slot_already_bound',
                     'account_slot_scope_mismatch','callback_outcome_unknown','callback_overloaded',
                     'resource_account_lease_held','resource_held_by_other_attempt','resource_state_isolated']
    assert all(code in codes for code in compatibility)
    evidence={'parent_nine_item_audit':{code:codes[code] for code in compatibility},
              'contracts':{'deny_claim':'resource_claim_tx.py:27-40 persists second argument or first as reason_code',
                           'ScriptAbort':'loop/script_runtime.py:78-84 message separate from reason_code keyword',
                           'P.Result_error':'api/ws/node.py:213,321 transport structured errors',
                           'claim_code_expressions':'pool_account_store.py:522-523; resource_claim_tx.py:292-297 feed deny_claim',
                           'callback_exception_consumer':'loop/script_callback.py:110-123 extracts only machine-shaped ValueError/PermissionError text; allow only audited fence sites'},
              'source_sha':SOURCE,'code_sources':dict(sorted(codes.items())),'location_functions':locations,
              'generator_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    (root/'tools/stall_projection_dictionary_sources.json').write_text(json.dumps(evidence,indent=2,sort_keys=True)+'\n')


if __name__=='__main__':main()
