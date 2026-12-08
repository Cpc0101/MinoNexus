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


def literals(tree):
    """Only explicit machine-code positions, never general string constants."""
    for node in ast.walk(tree):
        values = []
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            values += node.exc.args[:1]
        if isinstance(node, ast.Call):
            values += [k.value for k in node.keywords if k.arg in {'reason_code', 'code'}]
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ''
            if name == 'deny_claim':values += node.args[:1]
        if isinstance(node, ast.Assign) and any(
                (isinstance(t, ast.Name) and t.id in {'reason_code', 'code'})
                or (isinstance(t, ast.Attribute) and t.attr in {'reason_code', 'code'}) for t in node.targets):
            values.append(node.value)
        if isinstance(node, ast.Dict):
            values += [v for k,v in zip(node.keys,node.values) if isinstance(k,ast.Constant) and k.value in {'reason_code','code'}]
        for value in values:
            if isinstance(value,ast.Constant) and isinstance(value.value,str) and TOKEN.fullmatch(value.value):
                yield value.value, value.lineno


def main():
    paths = subprocess.check_output(['git','ls-tree','-r','--name-only',SOURCE,'mino_nexus'],cwd=SOURCE_ROOT,text=True).splitlines()
    codes = {};locations = {}
    for path in paths:
        if not path.endswith('.py'):continue
        raw = subprocess.check_output(['git','show',SOURCE+':'+path],cwd=SOURCE_ROOT)
        tree = ast.parse(raw)
        for code,line in literals(tree):codes.setdefault(code,[]).append({'file':path,'line':line,'kind':'explicit_machine_code'})
        if path in MODULES:
            functions = sorted({n.name for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))})
            locations[path] = functions
    import sqlalchemy.exc
    for module in (builtins,sqlalchemy.exc):
        for name,value in vars(module).items():
            if inspect.isclass(value) and issubclass(value,Exception) and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,119}',name):
                codes.setdefault(name,[]).append({'module':module.__name__,'kind':'public_exception_class'})
    root=Path(__file__).resolve().parents[1];report=root/'scripts/mcp-stall-report.py';text=report.read_text()
    start=text.index('CODES =');end=text.index('# Only known code coordinates',start)
    text=text[:start]+'CODES = frozenset('+repr(tuple(sorted(codes)))+')\n'+text[end:]
    tree=ast.parse(text);node=next(n for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='LOCATIONS' for t in n.targets))
    current=ast.literal_eval(node.value);current.update({k:set(v) for k,v in locations.items()})
    lines=text.splitlines(keepends=True);lines[node.lineno-1:node.end_lineno]=['LOCATIONS = '+repr({k:tuple(sorted(v)) for k,v in sorted(current.items())})+'\n'];report.write_text(''.join(lines))
    evidence={'source_sha':SOURCE,'code_sources':dict(sorted(codes.items())),'location_functions':locations,
              'generator_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    (root/'tools/stall_projection_dictionary_sources.json').write_text(json.dumps(evidence,indent=2,sort_keys=True)+'\n')


if __name__=='__main__':main()
