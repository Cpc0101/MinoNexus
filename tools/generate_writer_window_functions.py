"""Offline fixed-source function dictionary for the maintenance projection."""
import ast
import hashlib
import json
from pathlib import Path
import subprocess
SOURCE='603e9db66aedb627c761451dff4680f3747479bd'
REPO=Path('/tmp/hi3d-qa.fAhxS1/nexus-writer-observation')
ROOT=Path(__file__).resolve().parents[1]
PATH=ROOT/'scripts/nexus-writer-window.py'


def main():
    source=PATH.read_text();tree=ast.parse(source)
    literal=next(n.value.args[0] for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='MODULES' for t in n.targets))
    modules=literal.func.value.value.split()
    functions={};evidence={}
    for module in modules:
        raw=subprocess.check_output(['git','show',SOURCE+':mino_nexus/'+module],cwd=REPO)
        nodes=[n for n in ast.walk(ast.parse(raw)) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))]
        functions[module]=tuple(sorted({n.name for n in nodes}))
        evidence[module]={'sha256':hashlib.sha256(raw).hexdigest(),'functions':[{'name':n.name,'line':n.lineno} for n in nodes]}
    start=source.find('FUNCTIONS = ');end=source.index('ERRORS=')
    if start<0:start=end
    source=source[:start]+'FUNCTIONS = '+repr(dict(sorted(functions.items())))+'\n'+source[end:]
    PATH.write_text(source)
    (ROOT/'tools/writer-window-functions.json').write_text(json.dumps({'source_sha':SOURCE,'modules':evidence,'generator_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},indent=2,sort_keys=True)+'\n')


if __name__=='__main__':main()
