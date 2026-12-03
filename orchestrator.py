#!/usr/bin/env python3
"""
遊戲開發自動流程：協調器（只用 Python 標準函式庫）

兩段式流程：
  第一段「模型工坊」：每個模型獨立開發、測試，通過並經你確認後才「發布」
  第二段「遊戲整合」：遊戲只能用已發布的模型；遊戲關卡發現模型本身的問題，只能退回第一段

專案：每個遊戲一個專案資料夾 projects/<專案名>/，裡面放這個遊戲的設定、任務、清單、模型、遊戲程式、執行紀錄。
下面的指令都針對「目前專案」（記在 projects/.current）；要指定別的專案，在指令後面加 --project <專案名>。

指令：
  new-project <專案名> [--game 資料夾名]  建立新專案（從 templates/ 建立設定、任務、清單、models/、遊戲資料夾），並設為目前專案
  use <專案名>                            切換目前專案
  model <名稱> [--rounds N] [--dry-run]   跑某個模型的開發迴圈（模型工坊）
  lab <名稱>                              建出檢視器 HTML 讓你自己轉著看（不呼叫 AI）
  release <名稱>                          你確認後發布模型（必須剛通過迴圈、且檔案沒被改過）
  unrelease <名稱>                        撤回發布（遊戲階段會因此擋下）
  status                                  看每個模型的狀態與遊戲是否可以開工
  run [--rounds N] [--dry-run]            做遊戲：AI 反覆修改遊戲程式（在 auto/<時間> 分支上改，結束後切回原本的分支）
  gates                                   只跑遊戲的客觀關卡（不呼叫 AI）
  add-check "一句話" [--model 名稱]       把一條規則加進驗收清單（遊戲用或某模型專屬）

共同設計：agent 之間不直接對話，只透過檔案；先過客觀關卡再給審查者看；審查者「挑錯」；
視覺審查者在隔離資料夾裡只看得到截圖與清單；停不停由這支程式的規則決定。
"""
import argparse, datetime, difflib, hashlib, json, os, re, shlex, shutil, subprocess, sys, tempfile, time, webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent             # 工具本身
TEMPLATES = ROOT / 'templates'
PROJECTS = ROOT / 'projects'                        # 每個遊戲一個專案資料夾；整個不進工具的版控
CURRENT_FILE = PROJECTS / '.current'                # 目前專案的名稱
# 保護檔案的快照放在硬碟上的位置（見 Protect）：中途被強制停止、來不及還原時，下次靠它改回來
PROTECT_DIR = PROJECTS / '.protect'
GAME_GITIGNORE = 'node_modules/\ndist/\n'            # 遊戲資料夾的 .gitignore：套件和建置產物不進遊戲的版控（每輪都會 git add -A）
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$')   # 專案名稱、遊戲資料夾名稱：英數字、底線、連字號
# 專案裡你自己的檔案（相對於專案資料夾）：建立專案時從 templates/ 的同名範本複製；工具以後新增範本，缺的會自動補上
USER_FILES = ('flow.config.json', 'TASK.md', 'prompt.md', 'human-feedback.md', 'checks/visual-checklist.md', 'checks/model-checklist.md',
              'checks/arch-check.mjs')      # 架構檢查：放在專案的 checks/，做遊戲時 AI 開發者改不到


def ensure_user_files(p):
    """專案 p 裡缺的檔案從範本複製一份；已經存在的絕不覆蓋。回傳這次新建的檔案（相對路徑）"""
    created = []
    for rel_path in USER_FILES:
        dst, src = p / rel_path, TEMPLATES / rel_path
        if not dst.exists() and src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst); created.append(rel_path)
    return created


def merge_config(base, over):
    """設定合併：over 有的項目蓋過 base，dict 逐層合併。工具新增的設定項目，你舊的設定檔沒有也會用範本的預設值"""
    out = dict(base)
    for k, v in over.items():
        out[k] = merge_config(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(p):
    """專案 p 實際使用的設定 = templates/flow.config.json（預設值）＋ 專案的 flow.config.json（你的設定）"""
    base = json.loads((TEMPLATES / 'flow.config.json').read_text('utf-8')) if (TEMPLATES / 'flow.config.json').exists() else {}
    return merge_config(base, json.loads((p / 'flow.config.json').read_text('utf-8')))


def agent_md(name):
    """AI 角色說明：目前專案的 agents.local/ 有同名檔案就用你的客製版，否則用工具內建的 agents/"""
    local = P / 'agents.local' / name if P else None
    return read(local) if local and local.exists() else read(ROOT / 'agents' / name)


def project_names():
    return sorted(d.name for d in PROJECTS.iterdir() if d.is_dir() and NAME_RE.match(d.name)) if PROJECTS.is_dir() else []


def current_project():
    """目前專案的名稱；沒設定、或那個專案已經不在了，就是 None"""
    try:
        name = CURRENT_FILE.read_text('utf-8').strip()
    except OSError:
        return None
    return name if name in project_names() else None


def use_project(name):
    """把 name 記成目前專案（之後的指令與介面都針對它）"""
    if name not in project_names():
        raise ValueError(f'找不到專案 {name}（projects/{name}/）')
    CURRENT_FILE.write_text(name, 'utf-8')


# 目前專案的路徑與設定：由 set_project() 設定；還沒有任何專案時都是 None
P = CFG = PROJECT = MODELS = RELEASED = WS = None
CREATED = []                # 切換到專案時，從範本補上的檔案


def set_project(name):
    """切換到專案 name：讀它的設定，算出遊戲資料夾、模型資料夾、執行紀錄資料夾的位置"""
    global P, CFG, PROJECT, MODELS, RELEASED, WS, CREATED
    if name not in project_names():
        raise ValueError(f'找不到專案 {name}（projects/{name}/）')
    p = PROJECTS / name
    CREATED = ensure_user_files(p)
    P, CFG = p, load_config(p)
    PROJECT = (p / CFG['project_dir']).resolve()
    MODELS = (p / CFG.get('models_dir', 'models')).resolve()
    RELEASED = MODELS / '_released'
    RELEASED.mkdir(parents=True, exist_ok=True)
    WS = p / 'workspace'


def new_project(name, game='game'):
    """建立專案 projects/<name>/：設定、任務、清單、models/_released/、遊戲資料夾（含 shots.json 範本、git init），並設為目前專案"""
    if not NAME_RE.match(name or ''):
        raise ValueError('專案名稱只能用英文字母、數字、底線、連字號（例如 game-example）')
    if not NAME_RE.match(game or ''):
        raise ValueError('遊戲資料夾名稱只能用英文字母、數字、底線、連字號（例如 game）')
    p = PROJECTS / name
    if p.exists():
        raise ValueError(f'projects/{name} 已經存在')
    p.mkdir(parents=True)
    ensure_user_files(p)
    cfg_file = p / 'flow.config.json'
    c = json.loads(cfg_file.read_text('utf-8'))
    c['project_dir'], c['shots_spec'] = game, f'{game}/shots.json'      # 遊戲資料夾用你取的名字
    cfg_file.write_text(json.dumps(c, ensure_ascii=False, indent=2) + '\n', 'utf-8')
    (p / 'models' / '_released').mkdir(parents=True)
    g = p / game
    g.mkdir()
    shutil.copyfile(TEMPLATES / 'shots.json', g / 'shots.json')
    (g / '.gitignore').write_text(GAME_GITIGNORE, 'utf-8')   # 沒有它，每輪的 git add -A 會把 node_modules/、dist/ 一起 commit
    rc, out = sh(['git', 'init', '-b', 'main'], g, 60)     # 做遊戲時會開 auto/<時間> 分支，遊戲資料夾必須是 git 專案；只初始化，不 commit
    use_project(name)
    return p, (rc == 0, out)


REVIEW_JSON_RE = re.compile(r'```json[ \t]*\r?\n(.*?)```', re.S)   # 審查者輸出最後面那段 ```json … ``` 區塊
VERDICTS = ('APPROVED', 'CHANGES_REQUESTED')           # 審查者能給的結論
BAD_REVIEW = ('NO_VERDICT', 'BAD_FORMAT')              # 協調器判定的「審查者輸出不合格」：一律當沒通過
SEVERITIES = ('高', '中', '低')
SERIOUS = ('高', '中')                                  # 這兩種嚴重度會擋下通過、也會讓模型被退件
MODEL_NAME_RE = re.compile(r'^[\w\-]+$')               # 模型名稱（資料夾名稱）
RETRY_MARK = '【協調器：你上一次的輸出格式不對】'      # 審查者格式錯誤時重叫一次，提示詞會加上這段
SKIP_DIRS = {'.git', 'node_modules', '.venv', 'workspace', '.gemini-tmp', '__pycache__', 'dist'}   # 掃描檔案時略過的資料夾
SRC_EXT = {'.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.html', '.vue'}                          # 遊戲裡要檢查引用路徑的檔案類型
# 抓出 import … from '路徑'、export … from '路徑'、import('路徑')、require('路徑')、HTML 的 src="路徑" 裡的路徑（可以跨行）
IMPORT_RE = re.compile(r"""(?:\bimport\b[^'"`;]*?|\bexport\b[^'"`;]*?\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|\bsrc\s*=\s*)['"`]([^'"`]+)['"`]""")
GIT = ['git', '-c', 'user.name=game-flow', '-c', 'user.email=game-flow@local']


# ---------- 小工具 ----------
def log(*a):
    print(time.strftime('[%H:%M:%S]'), *a, flush=True)


def sh(cmd, cwd, timeout=900):
    """執行一行指令，回傳 (回傳碼, 輸出文字)"""
    try:
        r = subprocess.run(cmd, cwd=cwd, shell=isinstance(cmd, str), capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=timeout)
        return r.returncode, (r.stdout or '') + (r.stderr or '')
    except subprocess.TimeoutExpired:
        return 124, f'逾時（{timeout} 秒）'


def git(*args, cwd=None):
    return sh(GIT + list(args), cwd or PROJECT, 120)


def read(p, default=''):
    p = Path(p)
    return p.read_text('utf-8') if p.exists() else default


def sha256(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def tail(s, n=3000):
    return s if len(s) <= n else '…（前面省略）\n' + s[-n:]


def browser_args():
    return os.environ.get('FLOW_BROWSER_ARGS', CFG.get('browser_args', ''))


def rel(p):
    """顯示用：工具資料夾裡的檔案顯示相對路徑，外面的顯示完整路徑"""
    try:
        return str(Path(p).resolve().relative_to(ROOT)).replace('\\', '/')
    except ValueError:
        return str(p)


def inside(p, base):
    try:
        Path(p).resolve().relative_to(Path(base).resolve())
        return True
    except ValueError:
        return False


def walk_files(base, exclude=()):
    """列出 base 底下所有檔案（略過 SKIP_DIRS，以及 exclude 裡的檔案或資料夾）"""
    base, exclude = Path(base), {Path(e).resolve() for e in exclude} | {PROTECT_DIR.resolve()}   # 保護快照本身不算要保護的檔案
    if not base.is_dir():
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(base):
        d = Path(dirpath).resolve()
        dirnames[:] = [n for n in dirnames if n not in SKIP_DIRS and (d / n) not in exclude]
        out += [d / f for f in filenames if (d / f) not in exclude]
    return out


class Protect:
    """保護「AI 開發者不該動的檔案」：開發者上工前記下內容，做完後比對。
    範圍是整個工具資料夾（驗收清單、規格、設定、任務、關卡程式、AI 指令、已發布的模型…），
    只排除開發者本來就該改的地方。被改或被刪的檔案一律還原；多出來的新檔案只回報、不刪除。
    （否則開發者可以靠改驗收標準或改關卡程式來過關；它有 node 指令可用，不受工作資料夾限制）
    注意：開發者工作的這段時間，你自己在介面上改的檔案也會被還原，請等這一輪結束再改。
    快照除了記在記憶體，也寫一份到硬碟（PROTECT_DIR/snapshot/）：程式被強制結束（介面的「停止」、關掉視窗、當機）
    來不及還原時，介面停止後或下次開工前會用 recover_protect() 照它改回來。正常還原後就刪掉。"""
    def __init__(self, collect, backup=PROTECT_DIR):
        self.collect = collect                          # 回傳「要保護的檔案清單」的函式
        self.saved = {p: p.read_bytes() for p in collect() if p.is_file()}
        self.snap = Path(backup) / 'snapshot' if backup else None
        if self.snap:
            shutil.rmtree(self.snap, ignore_errors=True)
            (self.snap / 'files').mkdir(parents=True)
            index = {}
            for i, (p, b) in enumerate(self.saved.items()):
                (self.snap / 'files' / f'{i}.bin').write_bytes(b); index[str(p)] = f'{i}.bin'
            # 清單最後才寫：有 manifest.json 代表快照完整；寫到一半被停止就沒有清單，那時開發者也還沒開工，不用還原
            (self.snap / 'manifest.json').write_text(json.dumps(index, ensure_ascii=False), 'utf-8')

    def restore(self):
        """回傳 (被還原的檔案, 多出來的新檔案)"""
        changed = []
        for p, b in self.saved.items():
            if not p.exists() or p.read_bytes() != b:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b); changed.append(rel(p))
        added = [rel(p) for p in self.collect() if p not in self.saved]
        if self.snap:
            shutil.rmtree(self.snap, ignore_errors=True)
        return changed, added


def recover_protect(backup=PROTECT_DIR):
    """上次被強制停止、留下保護快照：照快照把被改過的受保護檔案改回來，回傳 (被還原的檔案, 改回來之前的版本存在哪裡)。
    改回來之前的版本另存到 PROTECT_DIR/recovered-<時間>/，萬一那是你停止後自己改的，還拿得回來"""
    snap = Path(backup) / 'snapshot'
    m = snap / 'manifest.json'
    changed, keep = [], None
    if m.exists():
        for path, fn in json.loads(m.read_text('utf-8')).items():
            p, b = Path(path), (snap / 'files' / fn).read_bytes()
            if p.exists() and p.read_bytes() == b:
                continue
            if p.exists():
                keep = keep or Path(backup) / f'recovered-{datetime.datetime.now():%Y%m%d-%H%M%S}'
                k = keep / rel(p).replace(':', '')               # 工具資料夾外面的檔案是完整路徑，去掉磁碟機的冒號
                k.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, k)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b); changed.append(rel(p))
    shutil.rmtree(snap, ignore_errors=True)
    return changed, keep


def recover_note():
    """開工前呼叫：上次被強制停止留下快照，就先還原並在紀錄裡說明"""
    changed, keep = recover_protect()
    if changed:
        log('上次中途被停止，來不及還原：已把這些受保護的檔案改回停止前的內容：' + '、'.join(changed))
        log(f'  改回來之前的版本存在 {rel(keep)}（如果那是你停止後自己改的，從那裡拿回來）')
    return changed


def fingerprint(*parts):
    """把好幾段文字合成一個指紋，用來判斷「這一輪跟上一輪是不是完全一樣」"""
    h = hashlib.sha1()
    for s in parts:
        h.update((s or '').encode('utf-8')); h.update(b'\0')
    return h.hexdigest()


def new_run_dir(prefix):
    """建立這次執行的資料夾 workspace/<prefix><時間>；同一秒內已經有同名的，就在後面加 -2、-3…"""
    base = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    run_id, n = base, 1
    while True:
        ws = WS / f'{prefix}{run_id}'
        try:
            ws.mkdir(parents=True)
            return run_id, ws
        except FileExistsError:
            n += 1; run_id = f'{base}-{n}'


# ---------- 呼叫 Gemini CLI（無頭模式）----------
def agent_model(slot):
    """依角色代號查該用哪個模型：先看 models.<代號>，沒填就用 model，再沒填就是 None（Gemini CLI 預設）"""
    return (CFG.get('models') or {}).get(slot) or CFG.get('model')


def hook_cmd(script):
    """組出給 Gemini CLI BeforeTool hook 執行的指令字串：
    Windows 上 Gemini CLI 會用 PowerShell 執行 hook，路徑用單引號並加 & 呼叫運算子（避免路徑有空白時被當成純字串）；
    其他平台用 bash，改以 shlex.quote 跳脫"""
    py, sc = str(Path(sys.executable)), str(Path(script))
    if os.name == 'nt':
        q = lambda s: "'" + s.replace("'", "''") + "'"
        return f'& {q(py)} {q(sc)}'
    return f'{shlex.quote(py)} {shlex.quote(sc)}'


def gemini_settings(role, tools=None, guard=None):
    """產生給 GEMINI_CLI_SYSTEM_SETTINGS_PATH 用的暫存系統設定檔：
    - tools：限制這個 agent 只能使用清單中的核心工具（tools.core）
    - guard：掛上 BeforeTool 守門員 hook（gates/guard.py）；開發者攔截寫檔工具，視覺審查者攔截讀檔工具以防越界。
      實際規則不寫在這裡，由 run_agent 放進環境變數 FLOW_GUARD_RULES
    - 開發者關閉 folderTrust：避免使用者全域啟用 folderTrust 時，未信任的專案資料夾把 auto_edit 降級成 default"""
    settings = {}
    tools_cfg = {}
    if tools:
        tools_cfg['core'] = list(tools)
    if guard:
        tools_cfg['enableHooks'] = True
        matcher = 'write_file|replace' if role == 'dev' else 'read_file'
        settings['hooks'] = {'BeforeTool': [{
            'matcher': matcher,
            'hooks': [{'name': 'flow-guard', 'type': 'command', 'command': hook_cmd(ROOT / 'gates' / 'guard.py')}]}]}
    if tools_cfg:
        settings['tools'] = tools_cfg
    if role == 'dev':
        settings['security'] = {'folderTrust': {'enabled': False}}
    if not settings:
        return None
    fd, path = tempfile.mkstemp(prefix='flow-gemini-', suffix='.json')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(settings, f, ensure_ascii=False)
    return Path(path)


def run_agent(role, prompt, cwd, tools, allowed, timeout, dry, slot, guard=None):
    """
    role    : dev / visual / code
    prompt  : 完整提示詞（用 stdin 傳入，非互動模式會自動讀取 stdin 並輸出結果後結束，也能避免命令列長度限制）
    tools   : 透過系統設定檔 tools.core 限制這個 agent 能用的核心工具清單（None 表示使用預設工具集）
    allowed : --allowed-tools 的清單，這些工具不需要詢問就能用（每個項目各傳一次 --allowed-tools）
    slot    : 角色代號（model_dev / model_visual / model_code / game_dev / game_visual / game_code），用來查要用哪個模型
    guard   : 守門員規則 {allow_files, allow_dirs, deny_files, hint, action}，有給就掛上 BeforeTool 守門員（gates/guard.py）。
              開發者用來擋下不准改的檔案（擋不到 shell 指令寫檔，所以呼叫端仍要用 Protect 做事後還原）；
              視覺審查者用來限制 read_file 只能讀隔離資料夾內的檔案
    """
    log(f'  {slot} 使用模型：' + (agent_model(slot) or 'Gemini CLI 預設'))
    if dry:
        ok_review = '（dry-run）\n```json\n{"verdict": "APPROVED", "defects": []}\n```\n'
        return {'dev': '## 這一輪做了什麼\n- （dry-run：沒有真的呼叫 AI）\n', 'visual': ok_review, 'code': ok_review}[role]
    exe = shutil.which(CFG['gemini_bin'])
    if not exe:
        sys.exit(f"找不到指令 {CFG['gemini_bin']}。請先安裝 Gemini CLI，或在 flow.config.json 的 gemini_bin 填完整路徑。")
    cmd = [exe, '--output-format', 'text']                                     # stdin 非 TTY 時自動進入無頭模式，不需帶已棄用的 -p
    cmd += ['--approval-mode', 'auto_edit' if role == 'dev' else 'default']    # 開發者自動允許改檔；審查者在非互動 default 下僅允許唯讀工具
    for tool in (allowed or ()):
        cmd += ['--allowed-tools', tool]                                       # Gemini CLI 的 --allowed-tools 每次只吃一個值，逐項傳入
    if agent_model(slot):
        cmd += ['--model', agent_model(slot)]
    env, settings = None, gemini_settings(role, tools, guard)
    if settings or guard:
        env = dict(os.environ)
        if settings:
            env['GEMINI_CLI_SYSTEM_SETTINGS_PATH'] = str(settings)             # 透過系統層級設定檔套用工具限制與 BeforeTool hook
        if guard:
            env['FLOW_GUARD_RULES'] = json.dumps(                              # 守門員從這個環境變數讀規則
                {k: [str(p) for p in guard.get(k, [])] for k in ('allow_files', 'allow_dirs', 'deny_files')}
                | {'hint': guard.get('hint', ''), 'action': guard.get('action', '修改')})
    try:
        r = subprocess.run(cmd, input=prompt, cwd=cwd, capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return f'（{role} 逾時 {timeout} 秒，沒有輸出）\n'
    finally:
        if settings:
            settings.unlink(missing_ok=True)
    if r.returncode != 0:
        return f'（{role} 執行失敗，回傳碼 {r.returncode}）\n{tail(r.stderr or r.stdout)}\n'
    return r.stdout


def agent_failed(role, out):
    """run_agent 回傳的是不是「逾時／執行失敗」的訊息（不是 agent 真的輸出）"""
    return out.startswith(f'（{role} 逾時') or out.startswith(f'（{role} 執行失敗')


# ---------- 審查結果（固定格式的 JSON）----------
def defect_line(d):
    """把一筆缺陷轉成一行字，給開發者、報告與 reopen.md 看"""
    tag = {'模型': f"[模型:{d.get('model')}]", '遊戲': '[遊戲]'}.get(d.get('target'), '')   # 模型工坊的審查者不分遊戲／模型，沒有標籤
    where = d.get('where', '').strip()
    return f"[{d['severity']}]{tag} {where}：{d['problem']}" if where else f"[{d['severity']}]{tag} {d['problem']}"


def parse_review(text):
    """解析審查者輸出最後面那段 ```json 區塊，並檢查格式。回傳：
      verdict：APPROVED／CHANGES_REQUESTED，或協調器判定的 NO_VERDICT（找不到 JSON）／BAD_FORMAT（格式不對）
      defects：缺陷清單（每筆有 severity、target、model、where、problem）
      error  ：格式錯在哪（沒錯就是空字串）
      note   ：協調器改判的說明（審查者判 APPROVED 卻列了高／中缺陷時）
      body   ：去掉 JSON 區塊後的文字（逐條對照、最不確定的事…）
    格式不對一律當沒通過（拿不準就不放行）。"""
    text = text or ''
    blocks = list(REVIEW_JSON_RE.finditer(text))
    if not blocks:
        return {'verdict': 'NO_VERDICT', 'defects': [], 'error': '找不到 ```json 區塊', 'note': '', 'body': text}
    m = blocks[-1]
    body = (text[:m.start()] + text[m.end():]).strip()
    bad = lambda e: {'verdict': 'BAD_FORMAT', 'defects': [], 'error': e, 'note': '', 'body': body}
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        return bad(f'JSON 解析失敗：{e}')
    if not isinstance(data, dict):
        return bad('JSON 最外層要是物件 {…}')
    errs = []
    if data.get('verdict') not in VERDICTS:
        errs.append(f"verdict 只能是 {' 或 '.join(VERDICTS)}，收到 {data.get('verdict')!r}")
    defects = data.get('defects')
    if not isinstance(defects, list):
        errs.append('defects 要是陣列 […]（沒有缺陷就寫 []）')
        defects = []
    clean = []
    for i, d in enumerate(defects, 1):
        if not isinstance(d, dict):
            errs.append(f'defects 第 {i} 筆要是物件 {{…}}'); continue
        if d.get('severity') not in SEVERITIES:
            errs.append(f"defects 第 {i} 筆的 severity 只能是 高／中／低，收到 {d.get('severity')!r}")
        if d.get('target') not in (None, '遊戲', '模型'):            # 沒寫 target 不算錯（模型工坊用不到），但不會退件模型
            errs.append(f"defects 第 {i} 筆的 target 只能是 遊戲 或 模型，收到 {d.get('target')!r}")
        if d.get('target') == '模型' and not (isinstance(d.get('model'), str) and MODEL_NAME_RE.match(d['model'])):
            errs.append(f"defects 第 {i} 筆是模型的問題，model 要寫模型名稱，收到 {d.get('model')!r}")
        if not isinstance(d.get('where', ''), str):
            errs.append(f'defects 第 {i} 筆的 where 要是文字')
        if not (isinstance(d.get('problem'), str) and d['problem'].strip()):
            errs.append(f'defects 第 {i} 筆的 problem 不能是空的')
        clean.append(d)
    if errs:
        return bad('；'.join(errs))
    v, note = data['verdict'], ''
    if v == 'APPROVED' and any(d['severity'] in SERIOUS for d in clean):   # 結論和缺陷互相矛盾：照比較嚴的算
        v, note = 'CHANGES_REQUESTED', '審查者判 APPROVED 卻列了高／中缺陷，協調器改判 CHANGES_REQUESTED'
    return {'verdict': v, 'defects': clean, 'error': '', 'note': note, 'body': body}


def verdict(text):
    return parse_review(text)['verdict']


def model_defects(text):
    """從審查意見挑出「要退回模型工坊」的缺陷，回傳 {模型名稱: [缺陷那一行, …]}。
    只算 JSON 裡 target 是「模型」、而且嚴重度是「高」或「中」的缺陷。
    文字段落（逐條對照、最不確定的事）提到模型不算，「低」也不算，避免審查者隨口提一句就把已發布的模型撤回。
    格式不對的輸出一筆都不算（那一輪本來就判沒通過）。"""
    found = {}
    for d in parse_review(text)['defects']:
        if d.get('target') == '模型' and d['severity'] in SERIOUS:
            found.setdefault(d['model'], []).append(defect_line(d))
    return found


def review_text(out):
    """給開發者看的審查意見：JSON 區塊換成固定格式的缺陷清單，讀起來跟以前一樣"""
    r = parse_review(out)
    if r['verdict'] in BAD_REVIEW:
        return f"{out.strip()}\n\n（協調器：審查者的輸出格式不對，這一輪視為沒通過。原因：{r['error']}）"
    L = [r['body'], '', '## 缺陷清單'] + ([f'{i}. {defect_line(d)}' for i, d in enumerate(r['defects'], 1)] or ['（無）'])
    if r['note']:
        L += ['', f"（協調器：{r['note']}）"]
    return '\n'.join(L + ['', f"VERDICT: {r['verdict']}"])


def review_agent(role, prompt, cwd, tools, allowed, dry, slot, guard=None):
    """呼叫審查者。輸出格式不對（不是逾時或執行失敗）就再叫一次，並告訴它錯在哪；第二次還是不對就照樣回傳（判沒通過）。
    重叫比整輪重來便宜：開發者這一輪的修改不會因為審查者寫錯格式而白費"""
    out = run_agent(role, prompt, cwd, tools, allowed, CFG['agent_timeout_sec'], dry, slot, guard)
    r = parse_review(out)
    if r['verdict'] not in BAD_REVIEW or agent_failed(role, out):
        return out
    log(f"  審查者輸出格式不對（{r['error']}），重叫一次…")
    retry = (prompt + f"\n\n---\n{RETRY_MARK}\n錯在：{r['error']}\n"
             '請重新完整做一次審查，並且最後一定要照「輸出格式」附上那段 ```json 區塊。')
    return run_agent(role, retry, cwd, tools, allowed, CFG['agent_timeout_sec'], dry, slot, guard)


def visual_review(role_md, shots_dir, shots, extra_files, checklist, dry, slot, refs=(), note=''):
    """視覺審查者：在系統暫存區的隔離資料夾裡，只放截圖、說明文字與清單（沒有程式碼、沒有開發者自評）。
    refs：人類提供的參考圖，放進子資料夾 ref/，跟截圖分開，檔名也不會撞到截圖
    note：截圖環境的補充說明，寫在 shots.md 開頭（例如模型檢視器的地板每格幾公尺）"""
    sandbox = Path(tempfile.mkdtemp(prefix='flow-visual-'))
    try:
        lines = ['# 每張截圖應該呈現什麼', ''] + ([note, ''] if note else [])
        for s in shots:
            shutil.copy(Path(shots_dir) / s['file'], sandbox / s['file'])
            lines += [f"## {s['file']}", s['describe'], '']
        (sandbox / 'shots.md').write_text('\n'.join(lines), 'utf-8')
        (sandbox / 'checklist.md').write_text(checklist, 'utf-8')
        names = ['shots.md', 'checklist.md']
        for fname, text in extra_files.items():
            (sandbox / fname).write_text(text, 'utf-8'); names.append(fname)
        if refs:
            (sandbox / 'ref').mkdir()
            for p in refs:
                shutil.copy(p, sandbox / 'ref' / p.name)
        prompt = (agent_md(role_md) + '\n\n---\n你的工作資料夾裡有這些文字檔：' + '、'.join(names) +
                  '\n以及這些截圖：\n' + '\n'.join('- ' + s['file'] for s in shots) +
                  (('\n以及人類提供的參考圖（不是截圖，是「應該長這樣」的參考）：\n' + '\n'.join('- ref/' + p.name for p in refs)) if refs else '') +
                  '\n請用 read_file 工具逐一開啟每一個檔案（圖片與文字都要看），然後依格式輸出。')
        # 只開放 read_file 工具，並掛 BeforeTool 讀檔守門員把存取範圍鎖死在隔離資料夾內（防止讀到專案程式碼或暫存目錄其他檔案）
        read_guard = {'allow_dirs': [sandbox], 'hint': '只能讀取隔離資料夾裡的截圖、參考圖與文字檔。', 'action': '讀取'}
        return review_agent('visual', prompt, sandbox, ['read_file'], ['read_file'], dry, slot, read_guard)
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def code_review(diff, task_text, cwd, dry, slot):
    limit = CFG['max_diff_chars']
    cut = ''
    if len(diff) > limit:                      # 太長要截斷時，明確告訴審查者後面還有內容，不要讓它以為已經看完
        cut = f'\n（注意：diff 太長，以上只顯示前 {limit} 字，後面省略了 {len(diff) - limit} 字。需要的話請用 read_file 工具開啟完整檔案。）\n'
    prompt = (agent_md('reviewer-code.md') + '\n\n---\n# 本次任務與完成標準\n' + task_text +
              '\n\n# 本輪程式碼差異（diff）\n```diff\n' + diff[:limit] + '\n```\n' + cut)
    ro_tools = ['read_file', 'search_file_content', 'glob', 'list_directory']
    return review_agent('code', prompt, cwd, ro_tools, ro_tools, dry, slot)


# =====================================================================
# 第一段：模型工坊
# =====================================================================
def model_dir(name):
    d = MODELS / name
    if not d.is_dir() or not (d / 'spec.json').exists():
        sys.exit(f'找不到模型 {name}（需要 {d}/spec.json 與 spec.md）。')
    return d


REF_EXTS = ('.png', '.jpg', '.jpeg', '.webp')     # 參考圖支援的格式
REF_MAX = 4                                         # 最多幾張（每輪開發者與審查者都會看，張數越多越花用量）
REF_MAX_BYTES = 5 * 1024 * 1024                     # 每張大小上限


def ref_images(d):
    """模型資料夾裡的參考圖：檔名以 ref 開頭的 png／jpg／webp。
    依主檔名排序（ref.png 一定排在 ref-side.png 前面，超過張數時先略過的是後面的）。
    回傳 (要用的檔案清單, 略過的 [(檔名, 原因)])；超過張數或大小的只略過，不讓流程失敗"""
    d = Path(d)
    if not d.is_dir():
        return [], []
    files = sorted((p for p in d.iterdir() if p.is_file() and p.name.lower().startswith('ref') and p.suffix.lower() in REF_EXTS),
                   key=lambda p: (p.stem.lower(), p.suffix.lower()))
    use, skip = [], []
    for p in files:
        size = p.stat().st_size
        if size == 0:
            skip.append((p.name, '是空檔案'))
        elif size > REF_MAX_BYTES:
            skip.append((p.name, f'超過 {REF_MAX_BYTES // 1024 // 1024}MB'))
        elif len(use) >= REF_MAX:
            skip.append((p.name, f'超過 {REF_MAX} 張'))
        else:
            use.append(p)
    return use, skip


def model_inputs(model_js, d, checklist, refs):
    """這一輪的「輸入」指紋：model.js、規格、驗收清單、參考圖。跟上一輪完全一樣，重跑檢查與審查的結果也會一樣"""
    return fingerprint(model_js, read(d / 'spec.md'), read(d / 'spec.json'), checklist, *(f'{p.name}:{sha256(p)}' for p in refs))


def spec_hashes(d, refs):
    """審查時對照的每個檔案各自的指紋（規格、兩份驗收清單、參考圖）。通過時記下，發布時再比一次：
    通過之後改了規格，那次通過就不算數（model.js 另外比對）。回傳 {顯示名稱: 指紋}，檔案不存在是 None"""
    files = {'spec.json': d / 'spec.json', 'spec.md': d / 'spec.md', 'checklist.md': d / 'checklist.md',
             'checks/model-checklist.md': P / 'checks' / 'model-checklist.md'}
    out = {k: (sha256(p) if p.exists() else None) for k, p in files.items()}
    out.update({f'參考圖 {p.name}': sha256(p) for p in refs})
    return out


def build_lab(name, out):
    rc, o = sh(['node', str(ROOT / 'lab' / 'build_lab.mjs'), str(MODELS / name), str(out)], ROOT, 300)
    return rc == 0, tail(o, 1500)


def gate_model(name, shots_dir):
    d = model_dir(name)
    fail = lambda e: {'ok': False, 'errors': [e], 'failed_checks': [], 'passed_checks': [], 'stats': None, 'shots': [], 'violations': []}
    if not (d / 'model.js').exists():
        return fail('model.js 還不存在')
    html = Path(shots_dir) / 'lab.html'
    Path(shots_dir).mkdir(parents=True, exist_ok=True)
    ok, o = build_lab(name, html)
    if not ok:
        return fail('檢視器建置失敗（model.js 語法錯誤？沒執行過 npm install？）：' + o)
    cmd = [sys.executable, str(ROOT / 'gates' / 'model_gate.py'), '--html', str(html), '--spec', str(d / 'spec.json'),
           '--out', str(shots_dir), '--viewport', CFG.get('model_viewport', '900x700')]
    if browser_args():
        cmd += ['--browser-args=' + browser_args()]
    if CFG.get('headed'):
        cmd += ['--headed']
    rc, o = sh(cmd, ROOT, 600)
    f = Path(shots_dir) / 'gate-result.json'
    if rc != 0 or not f.exists():
        return fail('模型關卡當掉：' + tail(o, 1500))
    return {'violations': [], **json.loads(f.read_text('utf-8'))}


def cmd_model(args):
    name, dry = args.name, args.dry_run
    d = model_dir(name)
    recover_note()                  # 上次被強制停止、受保護的檔案來不及還原：先改回來
    rounds = args.rounds or CFG.get('model_max_rounds', 5)
    run_id, ws = new_run_dir(f'model-{name}-')
    (ws / 'messages').mkdir(); (ws / 'snapshots').mkdir()
    status = {'kind': 'model', 'name': name, 'run_id': run_id, 'state': 'running', 'round': 0, 'history': [], 'model_sha': None, 'dry_run': bool(dry)}

    def save():
        (ws / 'status.json').write_text(json.dumps(status, ensure_ascii=False, indent=2), 'utf-8')

    mj = d / 'model.js'
    if mj.exists():
        shutil.copy(mj, ws / 'snapshots' / 'r00-model.js')
    cl = lambda: read(P / 'checks' / 'model-checklist.md') + '\n\n' + read(d / 'checklist.md')
    feedback = ''
    reopen = d / 'reopen.md'
    if reopen.exists():
        feedback = '## 遊戲整合階段退件（來自驗收的缺陷）\n' + reopen.read_text('utf-8')
    prev = None                     # 上一輪的結果（判斷「沒改動就沿用」與「卡住」用）
    no_change = same_fail = 0       # 連續「沒任何改動」的輪數、連續「客觀檢查失敗項目完全相同」的輪數
    for rnd in range(1, rounds + 1):
        status['round'] = rnd; save()
        log(f'===== 模型 {name}：第 {rnd} 輪 =====')
        entry = {'round': rnd}
        human = read(d / 'human-feedback.md')
        before = read(mj)
        refs, ref_skip = ref_images(d)            # 每輪重讀：你在兩輪之間加的參考圖，下一輪就會用上
        for f, why in ref_skip:
            log(f'  警告：參考圖 {f} {why}，這一輪略過（最多 {REF_MAX} 張、每張 {REF_MAX_BYTES // 1024 // 1024}MB 以內）')
        ref_text = ('\n\n# 參考圖\n這個資料夾裡有人類提供的參考圖：' + '、'.join(p.name for p in refs) +
                    '\n請先用 read_file 工具逐一開啟來看。參考圖用來對照整體輪廓、比例與配色；跟 spec.md 衝突時以 spec.md 為準。') if refs else ''

        log('模型開發者工作中…')
        prompt = (agent_md('model-dev.md') + f'\n\n---\n# 模型名稱\n{name}\n\n# spec.md（模型規格）\n' + read(d / 'spec.md') +
                  '\n\n# spec.json（客觀檢查條件與截圖角度）\n```json\n' + read(d / 'spec.json') + '\n```\n\n# 驗收清單\n' + cl() + ref_text +
                  # 輸出放系統暫存區：放在模型資料夾會被當成「偷加檔案」
                  f'\n\n# 自己檢查用的建置指令\n`node "{ROOT / "lab" / "build_lab.mjs"}" . "{Path(tempfile.gettempdir()) / f"flow-lab-{name}.html"}"`' +
                  '\n\n# 目前的 model.js\n```js\n' + (before or '（還沒有，請從頭建立）') + '\n```\n\n---\n# 上一輪回饋\n' + (feedback or '（第 1 輪，沒有回饋）') +
                  '\n\n---\n# 人類意見\n' + human + f'\n\n現在是第 {rnd} 輪（最多 {rounds} 輪）。')
        # 開發者上工前才記下要保護的檔案（除了這個模型的 model.js，整個工具資料夾都不准動）；
        # 每一輪重新記，你在兩輪之間改的規格、清單、意見才不會被誤還原
        protected = Protect(lambda: walk_files(ROOT, exclude=[mj]))
        guard = {'allow_files': [mj], 'hint': f'只能改 models/{name}/model.js。'}     # 改其他檔案在改之前就擋下
        try:
            dev_out = run_agent('dev', prompt, d, None,
                                ['read_file', 'replace', 'write_file', 'glob', 'search_file_content', 'list_directory', 'run_shell_command(node)'],
                                CFG['agent_timeout_sec'], dry, 'model_dev', guard)
        finally:
            reverted, added = protected.restore()      # 被 Ctrl+C 中斷也要還原
        (ws / 'messages' / f'r{rnd:02d}-dev.md').write_text(dev_out, 'utf-8')
        after = read(mj)
        shutil.copy(mj, ws / 'snapshots' / f'r{rnd:02d}-model.js') if mj.exists() else None
        diff = ''.join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), 'model.js(前)', 'model.js(後)'))
        entry['changed'] = bool(diff.strip())

        inputs = model_inputs(after, d, cl(), refs)
        hashes = spec_hashes(d, refs)                  # 這一輪審查對照的規格與清單；通過時記進 status，發布時比對
        if prev and inputs == prev['inputs'] and not reverted:
            log('這一輪沒有任何改動：沿用上一輪的檢查與審查結果，不再呼叫審查者（省 AI 用量）')
            g, vis_out, code_out = prev['g'], prev['vis'], prev['code']
            entry.update({k: prev['entry'][k] for k in ('gate', 'visual', 'code') if k in prev['entry']})
            entry['skipped'] = True
        else:
            log('模型關卡：建置檢視器、幾何檢查、多角度截圖…')
            g = gate_model(name, ws / 'shots' / f'r{rnd:02d}')
            entry['gate'] = g['ok']

            vis_out = code_out = ''
            if g['ok']:
                if CFG.get('model_reviewers', {}).get('visual', True):
                    log('視覺審查者（只看截圖）…')
                    vis_out = visual_review('reviewer-model-visual.md', ws / 'shots' / f'r{rnd:02d}', g['shots'],
                                            {'spec.md': read(d / 'spec.md')}, cl(), dry, 'model_visual', refs,
                                            f"截圖環境：地板方格每格 {g['stats'].get('grid_cell', 1)} 公尺（依模型大小調整）。")
                    (ws / 'messages' / f'r{rnd:02d}-review-visual.md').write_text(vis_out, 'utf-8')
                    entry['visual'] = verdict(vis_out)
                if CFG.get('model_reviewers', {}).get('code', False):
                    log('程式審查者…')
                    code_out = code_review(diff, read(d / 'spec.md'), d, dry, 'model_code')
                    (ws / 'messages' / f'r{rnd:02d}-review-code.md').write_text(code_out, 'utf-8')
                    entry['code'] = verdict(code_out)

        fb = [f'# 模型 {name} 第 {rnd} 輪回饋', '']
        if entry.get('skipped'):
            fb += ['- 這一輪你沒有做任何修改，所以沒有重新檢查。下面是上一輪的結果，問題都還在。', '']
        if reverted:
            fb += [f"- 警告：你改了不能改的檔案（{'、'.join(reverted)}），已還原。只能改 model.js。", '']
        if added:
            fb += [f"- 警告：你新增了檔案（{'、'.join(added)}）。只能改 model.js，不要新增其他檔案。", '']
        fb.append('## 客觀關卡')
        fb += [f'- 失敗：{e}' for e in g['errors']]
        fb += [f'- 違規：{v}（模型只能用程式產生，不能從網路載入圖片、模型、音效或程式庫）' for v in g.get('violations', [])]
        fb += [f'- 檢查不過：{c}' for c in g['failed_checks']]
        fb += [f'- 檢查通過：{c}' for c in g['passed_checks']]
        if g['stats']:
            fb.append(f"- 實測：尺寸 {g['stats']['size']}、包圍盒 {g['stats']['bbox_min']} ~ {g['stats']['bbox_max']}、三角形 {g['stats']['triangles']}")
        if vis_out:
            fb += ['', '## 視覺審查者意見', review_text(vis_out)]
        if code_out:
            fb += ['', '## 程式審查者意見', review_text(code_out)]
        feedback = '\n'.join(fb)
        (ws / 'messages' / f'r{rnd:02d}-feedback.md').write_text(feedback, 'utf-8')

        need = ['visual'] if CFG.get('model_reviewers', {}).get('visual', True) else []
        need += ['code'] if CFG.get('model_reviewers', {}).get('code', False) else []
        approved = g['ok'] and all(entry.get(k) == 'APPROVED' for k in need) and not reverted
        entry['approved'] = bool(approved)
        status['history'].append(entry); save()
        log('本輪結果：', json.dumps(entry, ensure_ascii=False))
        if approved:
            status['state'] = 'approved'; status['model_sha'] = sha256(mj); status['spec_hashes'] = hashes; break
        # 卡住偵測：比對「實際內容」，不比對 AI 評語（AI 每次用字都不同，比評語永遠不會判定卡住）
        fails = sorted(re.sub(r'[\\/]r\d{2}[\\/]', '/', x) for x in g['errors'] + g.get('violations', []) + g['failed_checks'])   # 去掉路徑裡的輪數
        no_change = no_change + 1 if entry.get('skipped') else 0
        same_fail = same_fail + 1 if (prev and fails and fails == prev['fails']) else 0
        prev = {'inputs': inputs, 'g': g, 'vis': vis_out, 'code': code_out, 'entry': entry, 'fails': fails}
        if rnd > 1 and max(no_change, same_fail) + 1 >= CFG['stall_rounds']:
            status['state'] = 'stalled'
            status['stall_reason'] = (f'連續 {no_change + 1} 輪沒有任何改動' if no_change >= same_fail
                                      else f'連續 {same_fail + 1} 輪客觀檢查失敗的項目完全相同')
            break
    else:
        status['state'] = 'max_rounds'
    if status['state'] == 'running':
        status['state'] = 'max_rounds'
    if status['state'] == 'approved' and reopen.exists():
        reopen.rename(d / f'reopen.done.{run_id}.md')       # 退件已處理
    save()
    names = {'approved': '通過，等你確認後發布', 'max_rounds': '達到輪數上限，仍未通過', 'stalled': '卡住'}
    L = [f"# 模型 {name}：{names.get(status['state'])}", '', f'執行編號：{run_id}', '']
    if status.get('stall_reason'):
        L += [f"卡住的原因：{status['stall_reason']}", '']
    L += ['| 輪 | 有改動 | 關卡 | 視覺 | 程式 | 通過 |', '|---|---|---|---|---|---|']
    for h in status['history']:
        chg = '無（沿用上一輪結果）' if h.get('skipped') else ('有' if h.get('changed') else '無')
        L.append(f"| {h['round']} | {chg} | {'過' if h.get('gate') else '不過'} | {h.get('visual', '—')} | {h.get('code', '—')} | {'過' if h['approved'] else '不過'} |")
    L += ['', '## 你現在要做的（人類檢查點）', '', f'1. 看截圖：`workspace/model-{name}-{run_id}/shots/`',
          f'2. 自己轉著看：`python orchestrator.py lab {name}`（建出檢視器並開啟，可拖曳旋轉、滾輪縮放）',
          f'3. 滿意：`python orchestrator.py release {name}`（發布後遊戲才能用）',
          f'4. 不滿意：把意見寫進 `models/{name}/human-feedback.md`，重要的規則用 `python orchestrator.py add-check "…" --model {name}` 存起來，再跑一次']
    (ws / 'REPORT.md').write_text('\n'.join(L), 'utf-8')
    print('\n' + '=' * 60 + f'\n模型 {name} 流程結束：{status["state"]}｜報告：{ws / "REPORT.md"}\n' + '=' * 60)
    notify(status['state'], ws / 'REPORT.md')


def latest_model_run(name):
    """找這個模型最近一次的工坊紀錄。資料夾名稱要完全符合 model-<名稱>-<日期>-<時間>[-編號]，
    否則找 axe 的紀錄時，會連 axe-2 的紀錄一起抓進來"""
    pat = re.compile(r'model-' + re.escape(name) + r'-(\d{8}-\d{6})(?:-(\d+))?$')
    runs = []
    for p in WS.glob(f'model-{name}-*'):
        m = pat.match(p.name)
        if m and (p / 'status.json').exists():
            runs.append(((m.group(1), int(m.group(2) or 1)), p))     # 依時間、再依同一秒內的編號排序
    return json.loads(read(max(runs)[1] / 'status.json')) if runs else None


def released_info(name):
    f = RELEASED / name / 'release.json'
    return json.loads(f.read_text('utf-8')) if f.exists() else None


def cmd_release(args):
    name = args.name
    d = model_dir(name)
    st = latest_model_run(name)
    if not st or st['state'] != 'approved':
        sys.exit(f'模型 {name} 最近一次工坊迴圈沒有通過，不能發布。先跑：python orchestrator.py model {name}')
    if st.get('dry_run') and not args.allow_dry_run:
        sys.exit('最近一次迴圈是 dry-run（沒有真的呼叫 AI，審查是假的），不能當成真的通過。請拿掉 --dry-run 再跑；只是測試流程才加 --allow-dry-run。')
    cur = sha256(d / 'model.js')
    if cur != st['model_sha']:
        sys.exit('model.js 在通過審查之後又被改動了，通過紀錄已失效。請重新跑一次 model 迴圈。')
    # 規格、驗收清單、參考圖也要跟通過時一樣：通過之後改了規格，那次審查對照的就不是現在的規格
    if 'spec_hashes' not in st:
        sys.exit('這次通過紀錄是舊版工具產生的，沒有記下當時的規格，無法確認規格之後有沒有被改。請重新跑一次 model 迴圈。')
    now = spec_hashes(d, ref_images(d)[0])
    changed = sorted(k for k in set(now) | set(st['spec_hashes']) if now.get(k) != st['spec_hashes'].get(k))
    if changed:
        sys.exit('這些檔案在通過審查之後被改過（或新增、刪除）：' + '、'.join(changed) + '。通過紀錄已失效，請重新跑一次 model 迴圈。')
    prev = released_info(name)
    ver = (prev['version'] + 1) if prev else 1
    out = RELEASED / name; out.mkdir(parents=True, exist_ok=True)
    shutil.copy(d / 'model.js', out / 'model.js')
    if (d / 'spec.md').exists():
        shutil.copy(d / 'spec.md', out / 'spec.md')    # 發布當時的規格：遊戲開發者看這份，之後改工坊的 spec.md 不會影響已發布的版本
    last_shots = sorted((WS / f"model-{name}-{st['run_id']}" / 'shots').glob('r*'))
    stats = json.loads(read(last_shots[-1] / 'gate-result.json'))['stats'] if last_shots else None
    info = {'name': name, 'version': ver, 'sha256': cur, 'spec_sha256': sha256(d / 'spec.json'),
            'released_at': datetime.datetime.now().isoformat(timespec='seconds'), 'approved_run': st['run_id'], 'dry_run': bool(st.get('dry_run')), 'stats': stats}
    (out / 'release.json').write_text(json.dumps(info, ensure_ascii=False, indent=2), 'utf-8')
    with (out / 'history.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps(info, ensure_ascii=False) + '\n')
    log(f'已發布 {name} v{ver} → {out / "model.js"}')


def cmd_unrelease(args):
    f = RELEASED / args.name / 'release.json'
    if not f.exists():
        sys.exit('這個模型目前沒有發布。')
    f.rename(f.with_name(f'release.revoked.{datetime.datetime.now():%Y%m%d-%H%M%S}.json'))
    log(f'已撤回 {args.name} 的發布；遊戲階段會被擋下，直到重新發布。')


def cmd_lab(args):
    model_dir(args.name)
    out = WS / 'lab' / f'{args.name}.html'
    ok, o = build_lab(args.name, out)
    if not ok:
        sys.exit(o)
    log('檢視器：', out)
    webbrowser.open(out.as_uri())


def cmd_status(args):
    log('模型狀態')
    for d in sorted(p for p in MODELS.iterdir() if p.is_dir() and not p.name.startswith('_')):
        st, rel = latest_model_run(d.name), released_info(d.name)
        run = st['state'] if st else '未跑過'
        relt = '未發布'
        if rel:
            same = (RELEASED / d.name / 'model.js').exists() and sha256(RELEASED / d.name / 'model.js') == rel['sha256']
            cur = (d / 'model.js').exists() and sha256(d / 'model.js') == rel['sha256']
            relt = f"v{rel['version']}" + ('（dry-run 假通過）' if rel.get('dry_run') else '') + ('' if same else '（發布檔被改動！）') + ('' if cur else '（工坊版本比發布版新）')
        print(f'  {d.name:12s} 最近一次工坊迴圈：{run:10s} 發布：{relt}')
    miss = [m for m in CFG.get('uses_models', []) if not released_info(m)]
    print('遊戲用到的模型：', CFG.get('uses_models', []))
    print('遊戲整合階段：', '可以開工' if not miss else f'被擋住（尚未發布：{miss}）')


# =====================================================================
# 第二段：遊戲整合
# =====================================================================
def gate_models():
    """遊戲只能用「已發布且沒被動過」的模型，也不能直接引用工坊裡的未發布版本"""
    bad = []
    for m in CFG.get('uses_models', []):
        rel = released_info(m)
        f = RELEASED / m / 'model.js'
        if not rel:
            bad.append(f'模型 {m} 尚未發布（或已撤回）'); continue
        if not f.exists() or sha256(f) != rel['sha256']:
            bad.append(f'模型 {m} 的發布檔與紀錄不符（被改動過）')
    # 掃遊戲裡所有程式檔的引用路徑（import / export from / import() / require，可以跨行），
    # 把相對路徑換算成實際位置：落在模型工坊裡、但不在 _released 底下，就是偷用未發布的版本
    for p in walk_files(PROJECT):
        if p.suffix.lower() not in SRC_EXT:
            continue
        text = read(p)
        for m in IMPORT_RE.finditer(text):
            spec = m.group(1).split('?')[0].split('#')[0]
            if not spec.startswith(('./', '../')):
                continue                                   # 套件名稱（例如 three）不是檔案路徑，不用檢查
            target = (p.parent / spec).resolve()
            if inside(target, MODELS) and not inside(target, RELEASED):
                ln = text.count('\n', 0, m.start(1)) + 1
                bad.append(f'{p.relative_to(PROJECT)}:{ln} 直接引用了未發布的模型（{spec}）；只能引用 models/_released/ 裡的版本')
    return {'ok': not bad, 'problems': bad}


def gate_build():
    rc, out = sh(CFG['build_cmd'], PROJECT, 600)
    return {'ok': rc == 0, 'output': tail(out, 2500)}


def gate_browser(shots_dir):
    entry = PROJECT / CFG['entry']
    if not entry.exists():
        return {'ok': False, 'errors': [f'找不到建置產物 {entry}'], 'shots': [], 'perf': None, 'violations': [], 'warnings': []}
    cmd = [sys.executable, str(ROOT / 'gates' / 'browser_gate.py'), '--entry', str(entry),
           '--spec', str((P / CFG['shots_spec']).resolve()), '--out', str(shots_dir), '--viewport', CFG['viewport']]
    if CFG.get('require_webgpu', True):
        cmd += ['--require-webgpu']
    if browser_args():
        cmd += ['--browser-args=' + browser_args()]
    if CFG.get('headed'):
        cmd += ['--headed']
    rc, out = sh(cmd, ROOT, 900)
    f = Path(shots_dir) / 'gate-result.json'
    if rc != 0 or not f.exists():
        return {'ok': False, 'errors': ['瀏覽器關卡本身當掉：' + tail(out, 1500)], 'shots': [], 'perf': None, 'violations': [], 'warnings': []}
    return json.loads(f.read_text('utf-8'))


def gate_perf(browser):
    p, t = browser.get('perf'), CFG.get('perf', {})
    if not p or (t.get('target_avg_ms') is None and t.get('target_p95_ms') is None):
        return {'ok': True, 'note': '沒設定效能目標，略過'}
    bad = []
    if t.get('target_avg_ms') is not None and p['avg_ms'] > t['target_avg_ms']:
        bad.append(f"平均 {p['avg_ms']} ms > 目標 {t['target_avg_ms']} ms")
    if t.get('target_p95_ms') is not None and p['p95_ms'] > t['target_p95_ms']:
        bad.append(f"p95 {p['p95_ms']} ms > 目標 {t['target_p95_ms']} ms")
    note = '（注意：無頭瀏覽器多半用軟體繪圖，數字不代表你的顯示卡）' if p.get('headless') else ''
    return {'ok': not bad, 'note': '；'.join(bad) + note if bad else '達標' + note}


def gate_extra():
    return [{'cmd': c, **dict(zip(('rc', 'output'), sh(c, PROJECT, 600)))} for c in CFG.get('extra_checks', [])]


def models_context():
    """給遊戲開發者與視覺審查者看：目前可用的已發布模型與規格"""
    parts = []
    for m in CFG.get('uses_models', []):
        rel = released_info(m)
        if not rel:
            continue
        path = os.path.relpath(RELEASED / m / 'model.js', PROJECT).replace('\\', '/')     # 從遊戲資料夾算起的相對路徑
        spec = RELEASED / m / 'spec.md'                 # 發布當時的規格；舊版工具發布的沒有這份，就讀工坊的
        parts.append(f"## 模型 {m}（已發布 v{rel['version']}，引用路徑（從遊戲資料夾根目錄算起）：{path}）\n" + read(spec if spec.exists() else MODELS / m / 'spec.md') +
                     f"\n尺寸/統計：{json.dumps(rel.get('stats'), ensure_ascii=False)}")
    return '\n\n'.join(parts) or '（沒有已發布的模型）'


# ---------- 遊戲資料夾的 git 分支 ----------
# 分支就像遊戲的「存檔槽」：你的程式在原本的分支（通常是 main）。做遊戲時，工具另開一個 auto/<時間> 分支給 AI 改，
# 結束後切回你原本的分支。AI 的修改只會在 auto/<時間> 裡，你滿意才自己合併。
def branch_note():
    """紙條：這次是從哪個分支開始的（中途被強制停止時，下次靠它切回去）"""
    return WS / 'game-branch.json'


def git_ok(*args):
    """執行 git，只回傳標準輸出；失敗就丟出錯誤（不能假裝成功、繼續讓 AI 改）"""
    try:
        r = subprocess.run(GIT + list(args), cwd=PROJECT, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {' '.join(args)} 逾時")
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失敗：\n{tail((r.stderr or '') + (r.stdout or ''), 800)}")
    return (r.stdout or '').strip()


def git_start(run_id):
    """開工前的 git 準備，回傳 (原本的分支, AI 用的新分支)。任何一步不對就丟出錯誤，AI 不會開工。"""
    if not (PROJECT / '.git').exists():
        # 遊戲資料夾還沒用 git：幫它建一個，並把目前的檔案存成第一個版本
        if not (PROJECT / '.gitignore').exists():
            (PROJECT / '.gitignore').write_text(GAME_GITIGNORE, 'utf-8')
        git_ok('init', '-b', 'main'); git_ok('add', '-A'); git_ok('commit', '-m', 'baseline', '--allow-empty')
        log('遊戲資料夾原本沒有 git，已建立 git 並把目前的檔案存成第一個版本（分支 main）')
    try:
        git_ok('rev-parse', '--verify', 'HEAD')
    except RuntimeError:
        raise RuntimeError(f'遊戲資料夾的 git 還沒有任何 commit。請先 commit 一次（git -C "{PROJECT}" add -A，再 git -C "{PROJECT}" commit -m 初始版本）再開始。')
    cur = git_ok('rev-parse', '--abbrev-ref', 'HEAD')
    if cur.startswith('auto/'):
        # 上一次被中途強制停止（例如按了介面的「停止」），沒切回原本的分支：先收尾
        try:
            note = json.loads(read(branch_note(), '{}') or '{}')
        except json.JSONDecodeError:
            note = {}
        if note.get('project') != str(PROJECT) or not note.get('base'):
            raise RuntimeError(f'遊戲資料夾停在 {cur} 分支（上次中途被停止），但找不到原本是哪個分支的紀錄。'
                               f'請自己切回你的分支（例如 git -C "{PROJECT}" checkout main）再開始。')
        if git_ok('status', '--porcelain'):
            git_ok('add', '-A'); git_ok('commit', '-m', '中途停止時留下的修改')
        git_ok('checkout', note['base'])
        log(f"上次中途被停止，停在 {cur}：已把留下的修改存進 {cur}，並切回 {note['base']}")
        cur = note['base']
    if cur == 'HEAD':
        raise RuntimeError(f'遊戲資料夾目前不在任何分支上（detached HEAD）。請先切到你的分支（例如 git -C "{PROJECT}" checkout main）再開始。')
    dirty = git_ok('status', '--porcelain')
    if dirty:
        raise RuntimeError('遊戲資料夾有還沒 commit 的修改。為了不動到你的分支，這次不開始。\n'
                           '請先 commit（或還原）下面這些檔案，再按一次開始：\n' + tail(dirty, 1500))
    branch = f'auto/{run_id}'
    branch_note().parent.mkdir(parents=True, exist_ok=True)
    branch_note().write_text(json.dumps({'project': str(PROJECT), 'base': cur, 'branch': branch}, ensure_ascii=False), 'utf-8')
    git_ok('checkout', '-b', branch)
    return cur, branch


def git_finish(base, branch):
    """結束時：把還沒存的修改存進 AI 的分支，再切回原本的分支。回傳要寫進報告的說明"""
    try:
        if git_ok('status', '--porcelain'):
            git_ok('add', '-A'); git_ok('commit', '-m', '結束時留下的修改')
        git_ok('checkout', base)
        branch_note().unlink(missing_ok=True)
        log(f'遊戲資料夾已切回 {base}；AI 的修改在 {branch} 分支')
        return f'遊戲資料夾已切回 `{base}`；AI 的修改都在 `{branch}` 分支。'
    except RuntimeError as e:
        log('切回原本的分支失敗：', e)
        return f'**切回 `{base}` 失敗**，遊戲資料夾還停在 `{branch}`。請自己切回：`git -C "{PROJECT}" checkout {base}`\n\n```\n{e}\n```'


def cmd_run(args):
    dry = args.dry_run
    rounds = args.rounds or CFG['max_rounds']
    if not PROJECT.is_dir():
        sys.exit(f'找不到遊戲資料夾 {PROJECT}。請到介面的「設定」確認遊戲資料夾（flow.config.json 的 project_dir）。')
    recover_note()                  # 上次被強制停止、受保護的檔案來不及還原：先改回來
    pre = gate_models()
    if not pre['ok']:
        print('遊戲整合階段被擋下（模型還沒準備好）：')
        [print('  -', p) for p in pre['problems']]
        print('先到模型工坊完成：python orchestrator.py status')
        sys.exit(3)
    run_id, ws = new_run_dir('')
    try:
        base, branch = git_start(run_id)
    except RuntimeError as e:
        shutil.rmtree(ws, ignore_errors=True)          # 剛建的空資料夾，沒開工就不留紀錄
        sys.exit(str(e))
    log('原本的分支：', base, '｜AI 用的分支：', branch)
    (ws / 'messages').mkdir()
    (WS / 'LATEST').write_text(run_id, 'utf-8')
    status = {'kind': 'game', 'run_id': run_id, 'state': 'running', 'round': 0, 'history': [], 'base': base, 'branch': branch}

    def save():
        (ws / 'status.json').write_text(json.dumps(status, ensure_ascii=False, indent=2), 'utf-8')

    shots = (P / CFG['shots_spec']).resolve()

    def protect_list():
        """遊戲開發者只能改遊戲資料夾；工具資料夾全部保護，遊戲資料夾裡的鏡頭清單（驗收標準）也保護"""
        files = walk_files(ROOT, exclude=[PROJECT])
        return files + [shots] if inside(shots, PROJECT) and shots.is_file() else files

    feedback = ''
    prev = None                     # 上一輪的結果（判斷「沒改動就沿用」與「卡住」用）
    no_change = same_fail = 0       # 連續「沒任何改動」的輪數、連續「客觀檢查失敗項目完全相同」的輪數
    checklist = lambda: read(P / 'checks' / 'visual-checklist.md')
    try:
        for rnd in range(1, rounds + 1):
            status['round'] = rnd; save()
            log(f'===== 遊戲第 {rnd} 輪 =====')
            entry = {'round': rnd}
            human = read(P / 'human-feedback.md')
            before = git_ok('rev-parse', 'HEAD')

            log('開發者工作中…')
            dev_prompt = (agent_md('dev.md') + '\n\n---\n# TASK.md\n' + read(P / 'TASK.md') +
                          '\n\n---\n# prompt.md（設計文件）\n' + read(P / 'prompt.md') +
                          '\n\n---\n# 可用的已發布模型（只能用，不能改）\n' + models_context() +
                          f"\n\n---\n# 專案建置指令\n{CFG['build_cmd']}\n\n---\n# 上一輪回饋\n" + (feedback or '（第 1 輪，沒有回饋）') +
                          '\n\n---\n# 人類意見\n' + human + f'\n\n現在是第 {rnd} 輪（最多 {rounds} 輪）。')
            protected = Protect(protect_list)          # 開發者上工前才記下，你在兩輪之間改的檔案不會被誤還原
            guard = {'allow_dirs': [PROJECT], 'deny_files': [shots],          # 改遊戲資料夾以外、或鏡頭清單，在改之前就擋下
                     'hint': f"只能改遊戲資料夾（{CFG['project_dir']}）裡的程式；鏡頭清單 {CFG['shots_spec']} 是驗收標準，不能改。"}
            try:
                dev_out = run_agent('dev', dev_prompt, PROJECT, None, CFG['dev_allowed_tools'], CFG['agent_timeout_sec'], dry, 'game_dev', guard)
            finally:
                reverted, added = protected.restore()  # 被 Ctrl+C 中斷也要還原
            (ws / 'messages' / f'r{rnd:02d}-dev.md').write_text(dev_out, 'utf-8')
            git_ok('add', '-A'); git_ok('commit', '-m', f'round {rnd}', '--allow-empty')
            diff = git_ok('diff', before, 'HEAD')
            entry['changed'] = bool(diff)

            # 這一輪的「輸入」：遊戲程式、驗收清單、鏡頭清單、任務、已發布模型。跟上一輪完全一樣，重跑結果也會一樣
            inputs = fingerprint(git_ok('rev-parse', 'HEAD^{tree}'), checklist(), read(shots), read(P / 'TASK.md'), models_context())
            shots_dir = ws / 'shots' / f'r{rnd:02d}'
            if prev and inputs == prev['inputs'] and not reverted:
                log('這一輪沒有任何改動：沿用上一輪的檢查與審查結果，不再呼叫審查者（省 AI 用量）')
                gm, gb, gbr, gp, gx, vis_out, code_out = prev['res']
                entry.update({k: prev['entry'][k] for k in ('models', 'build', 'browser', 'perf', 'extra', 'visual', 'code') if k in prev['entry']})
                entry['skipped'] = True
            else:
                log('關卡：模型是否已發布且未被動過…')
                gm = gate_models(); entry['models'] = gm['ok']
                log('關卡：建置…')
                gb = gate_build(); entry['build'] = gb['ok']
                gbr, gp, gx = None, None, []
                if gb['ok']:
                    log('關卡：瀏覽器（錯誤檢查、截圖、幀時間）…')
                    gbr = gate_browser(shots_dir); entry['browser'] = gbr['ok']
                    gp = gate_perf(gbr); entry['perf'] = gp['ok']
                    gx = gate_extra(); entry['extra'] = all(x['rc'] == 0 for x in gx)
                vis_out = code_out = ''
                if gm['ok'] and gb['ok'] and gbr and gbr['ok'] and gp['ok'] and all(x['rc'] == 0 for x in gx) and not reverted:
                    if CFG['reviewers'].get('visual'):
                        log('視覺審查者（只看截圖）…')
                        vis_out = visual_review('reviewer-visual.md', shots_dir, gbr['shots'], {'models.md': models_context()}, checklist(), dry, 'game_visual')
                        (ws / 'messages' / f'r{rnd:02d}-review-visual.md').write_text(vis_out, 'utf-8')
                        entry['visual'] = verdict(vis_out)
                    if CFG['reviewers'].get('code'):
                        log('程式審查者（看 diff）…')
                        # 連設計文件一起給：審查者要對照 prompt.md 的「程式架構」判斷結構問題
                        code_out = code_review(diff, read(P / 'TASK.md') + '\n\n# 設計文件（prompt.md）\n' + read(P / 'prompt.md'), PROJECT, dry, 'game_code')
                        (ws / 'messages' / f'r{rnd:02d}-review-code.md').write_text(code_out, 'utf-8')
                        entry['code'] = verdict(code_out)
            gates_ok = bool(gm['ok'] and gb['ok'] and gbr and gbr['ok'] and gp['ok'] and all(x['rc'] == 0 for x in gx) and not reverted)

            # 缺陷分流：缺陷清單裡標了 [模型:名稱]、且嚴重度高或中的，退回模型工坊，不交給遊戲開發者
            model_issues, unknown_tags = {}, {}
            for out in (vis_out, code_out):
                for m, lines in model_defects(out).items():
                    target = model_issues if (MODELS / m / 'spec.json').exists() else unknown_tags
                    target.setdefault(m, []).extend(lines)
            entry['model_defects'] = sorted(model_issues)
            if unknown_tags:
                entry['unknown_model_tags'] = sorted(unknown_tags)
                log('注意：審查者把缺陷標成不存在的模型，沒有退件：', '、'.join(sorted(unknown_tags)))

            fb = [f'# 第 {rnd} 輪回饋', '']
            if entry.get('skipped'):
                fb += ['- 這一輪你沒有做任何修改，所以沒有重新檢查。下面是上一輪的結果，問題都還在。', '']
            if reverted:
                fb += [f"- 警告：你改了遊戲資料夾以外、或驗收標準的檔案（{'、'.join(reverted)}），已還原。只能改遊戲資料夾裡的程式。", '']
            if added:
                fb += [f"- 警告：你在遊戲資料夾以外新增了檔案（{'、'.join(added)}）。只能改遊戲資料夾裡的程式。", '']
            if unknown_tags:
                fb += [f"- 審查者把缺陷標成不存在的模型（{'、'.join(sorted(unknown_tags))}），沒有退回模型工坊；這些缺陷請當成遊戲的問題處理。", '']
            fb.append('## 客觀關卡')
            fb.append(f"- 模型檢查：{'通過' if gm['ok'] else '失敗'}")
            fb += ['  - ' + p for p in gm['problems']]
            fb.append(f"- 建置：{'通過' if gb['ok'] else '失敗'}")
            if not gb['ok']:
                fb.append('```\n' + gb['output'] + '\n```')
            if gbr:
                fb.append(f"- 瀏覽器檢查：{'通過' if gbr['ok'] else '失敗'}")
                fb += ['  - ' + e for e in gbr['errors'] + gbr['violations']]
                fb.append(f"- 效能：{gp['note']}" + (f" ｜ 實測 {gbr['perf']}" if gbr.get('perf') else ''))
                for x in gx:
                    fb.append(f"- 自訂檢查 `{x['cmd']}`：{'通過' if x['rc'] == 0 else '失敗'}" + ('' if x['rc'] == 0 else '\n```\n' + tail(x['output'], 1200) + '\n```'))
            if vis_out:
                fb += ['', '## 視覺審查者意見（標 [模型:…] 的是模型本身的問題，不用你修；其中嚴重度高、中的已退回模型工坊）', review_text(vis_out)]
            if code_out:
                fb += ['', '## 程式審查者意見', review_text(code_out)]
            feedback = '\n'.join(fb)
            (ws / 'messages' / f'r{rnd:02d}-feedback.md').write_text(feedback, 'utf-8')

            approved = gates_ok and not model_issues and all(entry.get(k) == 'APPROVED' for k in ('visual', 'code') if CFG['reviewers'].get(k))
            entry['approved'] = bool(approved)
            status['history'].append(entry); save()
            log('本輪結果：', json.dumps(entry, ensure_ascii=False))
            if approved:
                status['state'] = 'approved'; break
            if model_issues:                    # 模型有問題：遊戲開發者修不了，停下來退件
                for m, lines in model_issues.items():
                    with (MODELS / m / 'reopen.md').open('a', encoding='utf-8') as f:
                        f.write(f'\n## 來自遊戲整合 {run_id} 第 {rnd} 輪\n' + '\n'.join('- ' + l.lstrip('-* ').strip() for l in lines) + '\n')
                    rf = RELEASED / m / 'release.json'          # 撤回發布：模型修好並重新發布之前，遊戲階段不能再開工
                    if rf.exists():
                        rf.rename(rf.with_name(f'release.revoked.{run_id}.json'))
                status['state'] = 'blocked_on_model'; status['blocked_models'] = sorted(model_issues); break
            # 卡住偵測：比對「實際內容」，不比對 AI 評語（AI 每次用字都不同，比評語永遠不會判定卡住）
            fails = sorted(gm['problems'] + ([] if gb['ok'] else ['建置失敗：' + re.sub(r'\d+', '', gb['output'])]) +
                           ((gbr['errors'] + gbr['violations']) if gbr else []) +
                           [f"自訂檢查失敗：{x['cmd']}" for x in gx if x['rc'] != 0])
            no_change = no_change + 1 if entry.get('skipped') else 0
            same_fail = same_fail + 1 if (prev and fails and fails == prev['fails']) else 0
            prev = {'inputs': inputs, 'res': (gm, gb, gbr, gp, gx, vis_out, code_out), 'entry': entry, 'fails': fails}
            if rnd > 1 and max(no_change, same_fail) + 1 >= CFG['stall_rounds']:
                status['state'] = 'stalled'
                status['stall_reason'] = (f'連續 {no_change + 1} 輪沒有任何改動' if no_change >= same_fail
                                          else f'連續 {same_fail + 1} 輪客觀檢查失敗的項目完全相同')
                break
        else:
            status['state'] = 'max_rounds'
    except RuntimeError as e:                   # git 出錯：停下來，不讓 AI 在不對的分支上繼續改
        status['state'] = 'error'; status['error'] = str(e)
        log('出錯停止：', e)
    finally:
        status['git'] = git_finish(base, branch)  # 不管怎麼結束（包括 Ctrl+C），都切回原本的分支
        if status['state'] == 'running':
            status['state'] = 'error'; status.setdefault('error', '流程被中斷')
        save()
    write_report(ws, status)
    print('\n' + '=' * 60 + f'\n遊戲流程結束：{status["state"]}｜報告：{ws / "REPORT.md"}\n' + '=' * 60)
    notify(status['state'], ws / 'REPORT.md')


def write_report(ws, status):
    names = {'approved': '通過（全部關卡與審查者都同意）', 'max_rounds': '達到輪數上限，仍未通過', 'stalled': '卡住',
             'blocked_on_model': '被模型擋住（模型有問題，已退回模型工坊）', 'error': '出錯停止'}
    base, branch = status['base'], status['branch']
    L = [f"# 這次做遊戲的報告：{names.get(status['state'], status['state'])}", '',
         f"- 執行編號：{status['run_id']}", f'- 原本的分支：`{base}`', f'- AI 修改用的分支：`{branch}`', '',
         status.get('git', ''), '']
    if status.get('stall_reason'):
        L += [f"卡住的原因：{status['stall_reason']}", '']
    if status.get('error'):
        L += ['出錯的原因：', '```', status['error'], '```', '']
    L += ['| 輪 | 有改動 | 模型 | 建置 | 瀏覽器 | 效能 | 視覺 | 程式 | 退回的模型 | 通過 |', '|---|---|---|---|---|---|---|---|---|---|']
    for h in status['history']:
        c = lambda k: {True: '過', False: '不過', None: '—'}.get(h.get(k), h.get(k, '—'))
        chg = '無（沿用上一輪結果）' if h.get('skipped') else ('有' if h.get('changed') else '無（開發者沒改任何檔案）')
        L.append(f"| {h['round']} | {chg} | {c('models')} | {c('build')} | {c('browser')} | {c('perf')} | {h.get('visual', '—')} | {h.get('code', '—')} | {'、'.join(h.get('model_defects', [])) or '—'} | {c('approved')} |")
    unknown = sorted({m for h in status['history'] for m in h.get('unknown_model_tags', [])})
    if unknown:
        L += ['', f"注意：審查者把缺陷標成不存在的模型（{'、'.join(unknown)}），沒有退件。請看 messages/ 裡的審查意見，自己判斷要不要手動退件。"]
    if status['state'] == 'blocked_on_model':
        L += ['', '## 模型被退件', '', *[f'- `{m}`：缺陷已寫進 `models/{m}/reopen.md`，下次跑 `python orchestrator.py model {m}` 時開發者會看到' for m in status.get('blocked_models', [])],
              '', '修好、通過、你確認並重新 release 之後，再做一次遊戲。']
    L += ['', '## 你現在要做的（人類檢查點）', '',
          f'1. 看每一輪的意見：`workspace/{status["run_id"]}/messages/`', f'2. 看截圖：`workspace/{status["run_id"]}/shots/`',
          f'3. 親自玩一次：先切到 AI 的分支 `git -C "{PROJECT}" checkout {branch}`，再打開建置產物',
          f'4. 看改了什麼：`git -C "{PROJECT}" diff {base}..{branch}`',
          f'5. 滿意才合併：`git -C "{PROJECT}" checkout {base}` 然後 `git -C "{PROJECT}" merge {branch}`',
          '6. 不滿意：把意見寫進 human-feedback.md（重要的規則用 add-check 存進驗收清單），再做一次']
    (ws / 'REPORT.md').write_text('\n'.join(L), 'utf-8')


def notify(state, report):
    if CFG.get('notify_cmd'):
        sh(CFG['notify_cmd'].replace('{state}', state).replace('{report}', str(report)), ROOT, 30)


def cmd_gates(args):
    ws = WS / 'gates-only'
    shutil.rmtree(ws, ignore_errors=True); ws.mkdir(parents=True)
    gm = gate_models(); log('模型檢查：', '通過' if gm['ok'] else '失敗'); [print('  -', p) for p in gm['problems']]
    gb = gate_build(); log('建置：', '通過' if gb['ok'] else '失敗'); print(gb['output'] if not gb['ok'] else '')
    if not gb['ok']:
        return 1
    br = gate_browser(ws)
    log('瀏覽器檢查：', '通過' if br['ok'] else '失敗'); [print('  -', e) for e in br['errors'] + br['violations']]
    gp = gate_perf(br)
    log('截圖：', [s['file'] for s in br['shots']]); log('幀時間：', br['perf']); log('效能關卡：', '通過' if gp['ok'] else '失敗', gp['note'])
    gx = gate_extra()
    for x in gx:
        log('自訂檢查', x['cmd'], '通過' if x['rc'] == 0 else '失敗')
        if x['rc'] != 0:
            print(tail(x['output'], 1200))           # 失敗原因（例如架構檢查列出的檔案與行號）
    log('輸出資料夾：', ws)
    # 過關條件跟做遊戲（run）一樣：模型、建置、瀏覽器、效能、自訂檢查全部通過
    return 0 if (gm['ok'] and br['ok'] and gp['ok'] and all(x['rc'] == 0 for x in gx)) else 1


def cmd_add_check(args):
    p = (MODELS / args.model / 'checklist.md') if args.model else (P / 'checks' / 'visual-checklist.md')
    if args.model:
        model_dir(args.model)
    with p.open('a', encoding='utf-8') as f:
        f.write(f"\n- {args.text}（{datetime.date.today()} 加入）")
    log('已加入驗收清單：', rel(p), '←', args.text)    # rel：模型資料夾設在工具資料夾外面也能顯示


def cmd_new_project(args):
    try:
        p, (git_ok_, git_out) = new_project(args.name, args.game)
    except ValueError as e:
        sys.exit(str(e))
    log(f'已建立專案 {args.name}：{p}，並設為目前專案')
    log(f'遊戲資料夾：{p / args.game}（已放 shots.json 範本）')
    if not git_ok_:
        log('警告：遊戲資料夾 git init 失敗，做遊戲前請自己在遊戲資料夾執行 git init -b main：' + tail(git_out, 300))
    log('接下來：填 TASK.md、prompt.md、遊戲資料夾裡的 shots.json；做遊戲前遊戲資料夾要有第一個 commit')


def cmd_use(args):
    try:
        use_project(args.name)
    except ValueError as e:
        sys.exit(f"{e}。現有的專案：{'、'.join(project_names()) or '（沒有）'}")
    log(f'目前專案：{args.name}')


def main():
    ap = argparse.ArgumentParser(description='遊戲開發自動流程協調器（模型工坊 → 發布 → 遊戲整合）')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--project', help='要操作的專案（projects/ 底下的資料夾名稱）；不寫就用目前專案')
    sub = ap.add_subparsers(dest='cmd', required=True)
    np_ = sub.add_parser('new-project'); np_.add_argument('name'); np_.add_argument('--game', default='game', help='遊戲資料夾名稱（預設 game）')
    sub.add_parser('use').add_argument('name')
    m = sub.add_parser('model', parents=[common]); m.add_argument('name'); m.add_argument('--rounds', type=int); m.add_argument('--dry-run', action='store_true')
    for k in ('lab', 'unrelease'):
        sub.add_parser(k, parents=[common]).add_argument('name')
    rl = sub.add_parser('release', parents=[common]); rl.add_argument('name'); rl.add_argument('--allow-dry-run', action='store_true')
    sub.add_parser('status', parents=[common])
    r = sub.add_parser('run', parents=[common]); r.add_argument('--rounds', type=int); r.add_argument('--dry-run', action='store_true')
    sub.add_parser('gates', parents=[common])
    c = sub.add_parser('add-check', parents=[common]); c.add_argument('text'); c.add_argument('--model')
    a = ap.parse_args()
    if a.cmd == 'new-project':
        return cmd_new_project(a)
    if a.cmd == 'use':
        return cmd_use(a)
    name = a.project or current_project()
    if not name:
        sys.exit('還沒有專案。先建立一個：python orchestrator.py new-project <專案名>（或在介面按「新增專案」）')
    try:
        set_project(name)
    except ValueError as e:
        sys.exit(f"{e}。現有的專案：{'、'.join(project_names()) or '（沒有）'}")
    log(f'專案：{name}')
    if CREATED:
        log('已從 templates/ 補上這個專案缺的檔案：' + '、'.join(CREATED))
    sys.exit({'model': cmd_model, 'lab': cmd_lab, 'release': cmd_release, 'unrelease': cmd_unrelease, 'status': cmd_status,
              'run': cmd_run, 'gates': cmd_gates, 'add-check': cmd_add_check}[a.cmd](a) or 0)


if __name__ == '__main__':
    main()
