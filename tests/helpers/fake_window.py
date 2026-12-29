"""測試用的假投影片視窗（另一個行程裡的 tkinter 視窗，內容是程式畫的色塊，沒有任何真的資料）。

從標準輸入一行一個指令：page N（換成第 N 頁）、title 標題、cover on|off（另開一個視窗蓋住它）、
iconify、restore、quit。每個指令做完印一行 ok；開好時先印 hwnd <數字>。
"""
import queue
import random
import sys
import threading
import tkinter as tk

W, H = 960, 540


def draw(c: tk.Canvas, n: int) -> None:
    """第 n 頁：白底、標題列、幾行「字」、一張「圖」；版面依頁數變（和真的換投影片一樣，變動的範圍夠大）。"""
    r = random.Random(n)
    c.delete("all")
    c.create_rectangle(0, 0, W, H, fill="#f5f5f5", outline="")
    c.create_rectangle(40, 30, 40 + r.randint(200, 600), 72, fill="#203050", outline="")
    left = r.random() < 0.5
    x0 = 60 if left else 420
    for i in range(r.randint(4, 7)):
        y = 110 + i * 55
        c.create_rectangle(x0, y, x0 + r.randint(200, 440), y + 22, fill="#606060", outline="")
    px = 560 if left else 60
    c.create_rectangle(px, 120, px + 340, 470, fill=f"#{r.randint(0, 255):02x}{r.randint(60, 200):02x}c0", outline="")


def main() -> None:
    root = tk.Tk()
    root.title(sys.argv[1] if len(sys.argv) > 1 else "測試投影片")
    root.geometry(f"{W}x{H}+120+80")
    c = tk.Canvas(root, width=W, height=H, highlightthickness=0)
    c.pack()
    draw(c, 1)
    cover = None
    cmds: queue.Queue[str] = queue.Queue()

    def reader() -> None:
        for line in sys.stdin:
            cmds.put(line.strip())
        cmds.put("quit")

    threading.Thread(target=reader, daemon=True).start()

    def poll() -> None:
        nonlocal cover
        try:
            while True:
                cmd = cmds.get_nowait()
                op, _, arg = cmd.partition(" ")
                if op == "quit":
                    root.destroy()
                    return
                if op == "page":
                    draw(c, int(arg))
                elif op == "title":
                    root.title(arg)
                elif op == "cover":
                    if arg == "on" and cover is None:
                        cover = tk.Toplevel(root)
                        cover.geometry(f"{W + 100}x{H + 100}+70+30")
                        cover.attributes("-topmost", True)
                        tk.Canvas(cover, width=W + 100, height=H + 100, bg="#00ff00", highlightthickness=0).pack()
                    elif arg == "off" and cover is not None:
                        cover.destroy()
                        cover = None
                elif op == "iconify":
                    root.iconify()
                elif op == "restore":
                    root.deiconify()
                root.update()
                print("ok", flush=True)
        except queue.Empty:
            pass
        root.after(20, poll)

    root.update()
    print("hwnd", int(root.wm_frame(), 16), flush=True)
    root.after(20, poll)
    root.mainloop()


if __name__ == "__main__":
    main()
