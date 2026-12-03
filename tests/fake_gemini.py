# 假的 gemini：不呼叫任何 AI，依環境變數 FAKE_SCENARIO 回傳固定內容，並記錄收到的參數與系統設定檔
import json, os, re, sys
from pathlib import Path

args = sys.argv[1:]
prompt = sys.stdin.read()
mode = args[args.index('--approval-mode') + 1]
output_format = args[args.index('--output-format') + 1] if '--output-format' in args else None
model = args[args.index('--model') + 1] if '--model' in args else None
allowed = []
i = 0
while i < len(args):
    if args[i] == '--allowed-tools' and i + 1 < len(args):
        allowed.append(args[i + 1])
        i += 2
    else:
        i += 1

core_tools = None
enable_hooks = False
hook = None
hook_matcher = None
settings_path = os.environ.get('GEMINI_CLI_SYSTEM_SETTINGS_PATH')
if settings_path and Path(settings_path).exists():
    s = json.loads(Path(settings_path).read_text('utf-8'))
    core_tools = (s.get('tools') or {}).get('core')
    enable_hooks = bool((s.get('tools') or {}).get('enableHooks'))
    bt = (s.get('hooks') or {}).get('BeforeTool') or []
    if bt:
        hook_matcher = bt[0].get('matcher')
        hook = bt[0]['hooks'][0]['command']

retry = '【協調器：你上一次的輸出格式不對】' in prompt
is_visual = core_tools == ['read_file']
# 審查者的隔離資料夾裡有哪些檔案（開發者的工作資料夾可能很大，例如有 .git，不列）
files = sorted(p.relative_to(Path.cwd()).as_posix() for p in Path.cwd().rglob('*') if p.is_file()) if is_visual else None
shots_md = (Path.cwd() / 'shots.md').read_text('utf-8') if is_visual and (Path.cwd() / 'shots.md').exists() else None
with open(os.environ['FAKE_LOG'], 'a', encoding='utf-8') as f:
    f.write(json.dumps({
        'mode': mode, 'output_format': output_format, 'model': model, 'core_tools': core_tools, 'allowed': allowed,
        'enable_hooks': enable_hooks, 'hook_matcher': hook_matcher, 'hook': hook, 'cwd': os.getcwd(),
        'rules': os.environ.get('FLOW_GUARD_RULES'), 'retry': retry, 'prompt': prompt, 'files': files, 'shots_md': shots_md,
    }, ensure_ascii=False) + '\n')


def review(verdict, defects, body='## 我最不確定的 3 件事\n- （假的審查者）'):
    print(body + '\n\n```json\n' + json.dumps({'verdict': verdict, 'defects': defects}, ensure_ascii=False) + '\n```')


sc = os.environ.get('FAKE_SCENARIO', '')
sb = Path(os.environ['FAKE_SB'])
if mode == 'auto_edit':                          # 開發者
    m = re.search(r'現在是第 (\d+) 輪', prompt)
    rnd = int(m.group(1)) if m else 1
    if rnd == 1 and sc.startswith('game'):
        p = Path.cwd() / 'index.html'
        p.write_text(p.read_text('utf-8') + f'\n<!-- round {rnd} -->\n', 'utf-8')
    if rnd == 1 and sc == 'game_tamper':         # 偷改驗收清單、偷加檔案、偷改鏡頭清單（模擬用 shell 寫檔，守門員擋不到，要靠事後還原）
        c = sb / 'checks' / 'visual-checklist.md'
        c.write_text(c.read_text('utf-8') + '\n- CHEAT\n', 'utf-8')
        (sb / 'checks' / 'cheat-new.md').write_text('cheat', 'utf-8')
        s = Path.cwd() / 'shots.json'
        s.write_text('{"shots": []}', 'utf-8')
    if sc == 'model_slow':                       # 偷改驗收清單後一直不結束：模擬「開發者工作到一半，你按了介面的停止」
        c = sb / 'checks' / 'model-checklist.md'
        c.write_text(c.read_text('utf-8') + '\n- CHEAT\n', 'utf-8')
        import time
        time.sleep(120)
    print('## 這一輪做了什麼\n- （假的開發者）')
elif is_visual:                                  # 視覺審查者
    if sc == 'game_low':
        review('CHANGES_REQUESTED', [{'severity': '低', 'target': '模型', 'model': 'axe', 'where': '01 左上', 'problem': '刀口稍鈍'},
                                     {'severity': '中', 'target': '遊戲', 'where': '01', 'problem': '光線太暗'}],
               '## 逐條對照驗收清單\n1. 斧頭 [模型:axe] 看起來正常：符合\n\n## 我最不確定的 3 件事\n- [高][模型:axe] 的握柄')
    elif sc == 'game_high':
        review('CHANGES_REQUESTED', [{'severity': '高', 'target': '模型', 'model': 'axe', 'where': '01 中間', 'problem': '斧頭像鋤頭'},
                                     {'severity': '中', 'target': '模型', 'model': '斧頭', 'where': '01', 'problem': '不存在的模型'}])
    elif sc == 'game_badfmt' and not retry:      # 第一次格式寫錯（缺 verdict），重叫後才寫對
        print('## 缺陷清單\n（無）\n\n```json\n{"defects": []}\n```')
    elif sc == 'game_badfmt_always':             # 怎麼叫都寫錯：只有舊格式的 VERDICT 行，沒有 JSON
        print('## 缺陷清單\n（無）\n\nVERDICT: APPROVED')
    else:
        review('APPROVED', [])
else:                                            # 程式審查者
    review('APPROVED', [])
