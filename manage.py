#!/usr/bin/env python3
"""Explicit install/uninstall; never starts or restarts Hermes."""
import argparse
from datetime import datetime, timezone
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from obsidian_memory.store import atomic

try:
    from ruamel.yaml import YAML
except ImportError:      # round-trip parser; PyYAML would reformat the user's config
    sys.exit('manage.py needs ruamel.yaml:\n'
             '  "' + sys.executable + '" -m pip install ruamel.yaml')

NAME = 'obsidian_memory'          # config key + python package name
DIRNAME = 'obsidian-memory'       # on-disk plugin directory (plugins.enabled uses 'obsidian-memory/obsidian_memory')
SRC = Path(__file__).resolve().parent          # whole plugin tree (package + CLI + tests)
SKIP = ('__pycache__','*.pyc','.git','.github','.DS_Store','embed-macos','*.sqlite3','*.before-obsidian-memory-*')

def backup(path):
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    saved=path.with_name(path.name+'.before-obsidian-memory-'+stamp)
    with os.fdopen(os.open(saved,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as f:
        f.write(path.read_bytes())
        f.flush()
        os.fsync(f.fileno())
    return saved

def build_helper(stage):
    """Compile the Apple NaturalLanguage helper.

    Missing Xcode CLT or a non-macOS host is not an install failure: the plugin
    degrades to keyword-only retrieval. Never leave a half-built binary behind.
    """
    pkg = stage/NAME
    helper = pkg/'embed-macos'
    if helper.is_file():
        return True
    if sys.platform != 'darwin':
        print('Note: not macOS — semantic layer disabled (keyword-only retrieval).')
        return False
    try:
        subprocess.run(['xcrun','swiftc','-O',str(pkg/'Embed.swift'),'-o',str(helper)],check=True)
        subprocess.run([str(helper),'en'],input='I prefer photography.',text=True,
                       capture_output=True,check=True,timeout=5)
        return True
    except (OSError, subprocess.CalledProcessError) as exc:
        helper.unlink(missing_ok=True)
        print(f'Note: semantic helper unavailable ({type(exc).__name__}) — keyword-only retrieval.')
        return False


def yaml_text(yaml_, cfg):
    """Serialise and re-parse before writing.

    ruamel's round-trip emitter has one nasty case: a block sequence whose key
    carries an end-of-line comment serialises an emptied list as a bare ``[]`` at
    column 0, which is not valid YAML. Writing that would make Hermes unable to
    read its own config, so we refuse instead of shipping it.
    """
    buf = io.StringIO()
    yaml_.dump(cfg, buf)
    text = buf.getvalue()
    try:
        YAML().load(text)
    except Exception as exc:
        sys.exit(f'Refusing to write config.yaml: round-trip invalid YAML ({type(exc).__name__})')
    return text


def main():
    p=argparse.ArgumentParser()
    p.add_argument('action',choices=['install','uninstall','disable','enable','status'])
    p.add_argument('--home',type=Path,default=Path(os.environ.get('HERMES_HOME') or Path.home()/'.hermes'))
    p.add_argument('--vault',type=Path,default=Path.home()/'Documents'/'ObsidianVault')
    p.add_argument('--telegram-owner',default='')
    p.add_argument('--no-cli',action='store_true')
    p.add_argument('--engine',choices=['mesh','tree','legacy'],default='mesh')
    p.add_argument('--semantic',choices=['fallback','blend','off'],default='fallback')
    args=p.parse_args()
    home=args.home.expanduser().resolve(strict=True)
    config=home/'config.yaml'
    dest=home/'plugins'/DIRNAME
    flag=home/'obsidian-memory.disabled'
    if config.is_symlink() or dest.parent.is_symlink() or dest.is_symlink():
        p.error('Symlink in installation target')
    if args.action=='status':
        print({'plugin_installed':dest.is_dir(),'paused':flag.exists(),'config':str(config)})
        return
    if args.action=='disable':
        atomic(flag,'Paused\n'); return
    if args.action=='enable':
        if not dest.is_dir(): p.error('Plugin not installed')
        flag.unlink(missing_ok=True); return
    yaml=YAML()
    yaml.width=4096          # keep long paths on a single line
    yaml.preserve_quotes=True
    raw=config.read_text(encoding='utf-8')
    cfg=yaml.load(raw)
    if not isinstance(cfg,dict): p.error('Invalid Hermes configuration')
    flags=cfg.setdefault('plugins',{})
    enabled=flags.setdefault('enabled',[])
    if not isinstance(enabled,list): p.error('plugins.enabled is not a list')
    if args.action=='install':
        vault=args.vault.expanduser().resolve(strict=True)
        if not vault.is_dir(): p.error('Vault is not a directory')
        if args.telegram_owner and not args.telegram_owner.isdecimal(): p.error('Invalid Telegram owner ID')
        if dest.exists() or NAME in cfg or NAME in enabled or NAME in flags.get('disabled',[]):
            p.error('Existing plugin/config detected; nothing overwritten')
        dest.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.stage-obsidian-',dir=dest.parent) as tmp:
            stage=Path(tmp)/DIRNAME
            shutil.copytree(SRC,stage,ignore=shutil.ignore_patterns(*SKIP))
            build_helper(stage)
            enabled.append(f'{DIRNAME}/{NAME}')
            enabled.fa.set_flow_style()      # emit the short list inline to avoid the ruamel pitfall above
            cfg[NAME]={'enabled':True,'vault':str(vault),'cli':not args.no_cli,'telegram_owner_id':args.telegram_owner,'capture':True,'refresh_seconds':5,'max_context_bytes':850,'engine':args.engine,'semantic':args.semantic,'priority':True,'debug':False}
            text=yaml_text(yaml,cfg)
            if config.read_text(encoding='utf-8')!=raw: p.error('Config changed during setup')
            print('Config backup:',backup(config))
            os.rename(stage,dest)
            try:
                atomic(config,text)
            except Exception:
                os.rename(dest,stage)
                raise
        print('Installed. Restart the CLI or, when ready, the gateway to load it.')
        if flag.exists(): print('Memory is paused; run manage.py enable to resume it.')
    else:
        if not dest.is_dir() and NAME not in cfg and NAME not in enabled:
            print('Not installed'); return
        # Immediately stop callbacks in old Gateway processes too.
        atomic(flag,'Uninstalled\n')
        cfg.pop(NAME,None)
        # plugins.enabled stores 'obsidian-memory/obsidian_memory', not the bare name;
        # the old check never matched and left a dangling entry after uninstall.
        for entry in (f'{DIRNAME}/{NAME}',NAME):
            while entry in enabled: enabled.remove(entry)
        enabled.fa.set_flow_style()
        text=yaml_text(yaml,cfg)
        if config.read_text(encoding='utf-8')!=raw: p.error('Config changed during uninstall; plugin paused')
        print('Config backup:',backup(config))
        atomic(config,text)
        if dest.is_dir():
            archive=home/'obsidian-memory-cache'/('uninstalled-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
            archive.parent.mkdir(mode=0o700,exist_ok=True)
            os.rename(dest,archive)
            print('Plugin archived:',archive)
        print('Uninstalled. Markdown and index cache retained.')

if __name__=='__main__':
    main()
