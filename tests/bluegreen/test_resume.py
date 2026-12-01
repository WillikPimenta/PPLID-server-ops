import json,subprocess,os
from pathlib import Path
import pytest
from deploy.bluegreen.resume import validate_resume
from deploy.bluegreen.processes import identity

@pytest.fixture
def incomplete(tmp_path):
    release=tmp_path/'release';release.mkdir()
    def git(*args):return subprocess.check_output(['git','-C',str(release),*args],text=True).strip()
    git('init','-q');(release/'app.py').write_text('original=True\n')
    (release/'.gitignore').write_text('meta.json\n')
    meta=release/'automacoes/sistematest.egg-info';meta.mkdir(parents=True);(meta/'PKG-INFO').write_text('original metadata')
    git('add','.');git('-c','user.name=Isolated Test','-c','user.email=test@example.invalid','commit','-qm','fixture')
    sha=git('rev-parse','HEAD');receipt=tmp_path/'receipt.json'
    data={'phase':'failed','success':False,'treeEmpty':True,'shaFull':sha,'release':str(release),'owner':{'pid':99999999,'created':0,'exe':'absent','cmdline':[]}}
    receipt.write_text(json.dumps(data));return release,sha,receipt,data

def test_accepts_failed_empty_tree_and_generated_metadata_only(incomplete):
    release,sha,receipt,_=incomplete
    (release/'automacoes/sistematest.egg-info/PKG-INFO').write_text('generated metadata')
    assert validate_resume(release,sha,receipt)['treeEmpty'] is True
    assert not (release/'meta.json').exists()

@pytest.mark.parametrize('field,value',[('treeEmpty',False),('phase','building'),('shaFull','0'*40)])
def test_rejects_unconfirmed_or_different_build(incomplete,field,value):
    release,sha,receipt,data=incomplete;data[field]=value;receipt.write_text(json.dumps(data))
    with pytest.raises(RuntimeError):validate_resume(release,sha,receipt)

def test_rejects_changed_application_source(incomplete):
    release,sha,receipt,_=incomplete;(release/'app.py').write_text('changed=True\n')
    with pytest.raises(RuntimeError):validate_resume(release,sha,receipt)

def test_rejects_untracked_source(incomplete):
    release,sha,receipt,_=incomplete;(release/'extra.py').write_text('injected=True\n')
    with pytest.raises(RuntimeError):validate_resume(release,sha,receipt)

def test_rejects_live_previous_owner(incomplete):
    release,sha,receipt,data=incomplete;data['owner']=identity(os.getpid());receipt.write_text(json.dumps(data))
    with pytest.raises(RuntimeError):validate_resume(release,sha,receipt)

def test_rejects_completed_artifact(incomplete):
    release,sha,receipt,_=incomplete;(release/'meta.json').write_text(json.dumps({'built':True}))
    with pytest.raises(RuntimeError):validate_resume(release,sha,receipt)
