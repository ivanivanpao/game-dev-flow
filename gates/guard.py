"""
檔案存取守門員（Gemini CLI 的 BeforeTool hook）

Gemini CLI 執行受保護的工具「之前」會先呼叫這支程式，確認目標檔案是否在允許範圍內：
  - 開發者（write_file／replace）：防止修改驗收標準或工具本身
  - 視覺審查者（read_file）：防止越界讀取隔離資料夾外的專案程式碼

回傳協定（對應 Gemini CLI BeforeTool hook）：
  - 放行：印出 {} 到 stdout，結束碼 0
  - 擋下：把原因印到 stderr，結束碼 2（Gemini CLI 會轉成 deny 決策並把原因回給模型，讓它當場換做法）

規則由協調器（orchestrator.py 的 run_agent）放在環境變數 FLOW_GUARD_RULES（JSON 字串）：
  allow_files：允許存取的檔案（完整路徑）
  allow_dirs ：這些資料夾裡的檔案都可以存取
  deny_files ：就算在 allow_dirs 裡也不准存取（例如遊戲資料夾裡的鏡頭清單）
  hint       ：被擋下時告訴 AI 它的允許範圍
  action     ：動作名稱，預設「修改」（視覺審查者傳「讀取」）

注意：
  - 這支程式自己出錯（沒有規則、讀不懂輸入）時一律擋下（拿不準就不放行）。
  - 對開發者而言，它只擋得到 Gemini CLI 的改檔工具（write_file／replace），擋不到 shell（例如 node 指令直接寫檔），
    所以協調器「做完後比對、還原」的機制（Protect）仍然保留，當最後一道防線。
"""
import json, os, sys


def norm(p, base=None):
    """轉成可以直接比較的完整路徑：相對路徑以 base 為起點、解開 .. 與捷徑、Windows 不分大小寫"""
    if base and not os.path.isabs(p):
        p = os.path.join(base, p)
    return os.path.normcase(os.path.realpath(p))


def inside(p, d):
    """p 是否在資料夾 d 裡面（兩者都要先經過 norm）"""
    try:
        return os.path.commonpath([p, d]) == d
    except ValueError:                   # 不同磁碟機（例如 C: 與 D:）沒有共同路徑
        return False


def allowed(path, rules):
    if path in {norm(f) for f in rules.get('deny_files', [])}:
        return False
    if path in {norm(f) for f in rules.get('allow_files', [])}:
        return True
    return any(inside(path, norm(d)) for d in rules.get('allow_dirs', []))


def block(msg):
    print(msg, file=sys.stderr)
    return 2


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')            # 錯誤訊息有中文；Windows 預設編碼不是 UTF-8
    try:
        rules = json.loads(os.environ['FLOW_GUARD_RULES'])
        action = rules.get('action') or '修改'
        data = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))   # Gemini CLI 從標準輸入傳 JSON 進來（utf-8-sig：開頭有 BOM 也讀得懂）
        ti = data.get('tool_input') or {}
        raw = ti.get('file_path') or ti.get('path')                      # write_file／replace／read_file 皆使用 file_path（相容 path）
        if not raw:
            return block(f"看不出這次要{action}哪個檔案（工具：{data.get('tool_name')}），先擋下。{rules.get('hint', '')}")
        if allowed(norm(raw, data.get('cwd')), rules):
            print('{}')                                                  # Gemini CLI BeforeTool 放行時輸出合法 JSON 物件
            return 0
        if action == '讀取':
            return block(f"不能讀取這個檔案：{raw}。這是隔離資料夾以外的路徑。{rules.get('hint', '')}")
        return block(f"不能修改這個檔案：{raw}。這是驗收標準或工具本身，就算改了也會被還原。{rules.get('hint', '')}")
    except Exception as e:                                               # 守門員自己出錯：擋下，不放行
        return block(f'檔案存取檢查程式出錯，這次操作先擋下：{type(e).__name__}: {e}')


if __name__ == '__main__':
    sys.exit(main())
