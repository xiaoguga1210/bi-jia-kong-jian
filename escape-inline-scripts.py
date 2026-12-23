#!/usr/bin/env python3
"""把 JS 内嵌进 index.html 前必须跑的转义 + 自检。

为什么需要：GitHub 版是单文件，整包 JS（数据层 + React 界面）内嵌在
<script> 里。HTML 解析器不看 JS 字符串/正则的边界，只要在脚本正文里
看到下面三种字面量，就会提前结束脚本，后半段代码被当正文渲染成满屏代码：

1. `</script>` —— 直接闭合脚本。React 源码里就有 innerHTML="<script></script>"。
2. `<!--` —— 进入 script-data-escaped 状态；之后再出现 `<script` 就进入
   double-escaped 状态，真正的 `</script>` 只退出一层、不闭合。
   数据层剥 HTML 注释的正则 /<!--[\\s\\S]*?-->/ 里就有它。
3. `<script` —— 只在第 2 种状态下有害，但一并转义，防组合出事。

转义方式（JS 字符串、正则、快照对象字面量里语义都不变）：
    </script  ->  <\\/script     (\\/ 在字符串和正则里都是 /)
    <!--      ->  <\\!--         (\\! 在字符串和正则里都是 !)
    <script   ->  \\x3cscript    (\\x3c 在字符串和正则里都是 <)

用法：
    python3 escape-inline-scripts.py index.html          # 就地修复并自检
    python3 escape-inline-scripts.py --check index.html  # 只自检，不改文件

自检会用 HTML 解析器按浏览器规则切脚本，断言：恰好 2 个内嵌脚本、
界面脚本以 render 调用结尾、正文里没有代码文字。任何一条不过就报错退出，
不要把没过自检的 index.html 推上 GitHub。
"""

import re
import sys
from html.parser import HTMLParser

# 真正的结构性标签：开标签在行首（4 空格缩进），闭标签独占一行、
# 后面跟下一个脚本或 </body>。组装 index.html 时保持这个格式，
# 转义时先把它们保护起来，就不会误伤。
REAL_OPEN = re.compile(r"(?m)^    <script(?: type=\"module\")?>")
REAL_CLOSE = re.compile(r"(?m)^</script>(?=\n(?:    <script type=\"module\">|  </body>))")


def escape_js(source: str) -> str:
    """转义一段将要内嵌进 <script> 的 JS 源码。"""
    source = re.sub(r"</(script)", r"<\\/\1", source, flags=re.I)
    source = source.replace("<!--", r"<\!--")
    source = re.sub(r"<(script)", r"\\x3c\1", source, flags=re.I)
    return source


def fix_html(html: str) -> str:
    """修复已组装的 index.html：只转义脚本正文里的危险字面量。"""
    saved: list[str] = []

    def protect(m: re.Match) -> str:
        saved.append(m.group(0))
        return f"\x00REAL_TAG_{len(saved) - 1}\x00"

    # 先保护闭标签（它的识别要看下一行的开标签），再保护开标签。
    protected, n_close = REAL_CLOSE.subn(protect, html)
    protected, n_open = REAL_OPEN.subn(protect, protected)
    if n_open != 2 or n_close != 2:
        raise SystemExit(
            f"结构性标签数量不对（开 {n_open}、闭 {n_close}，应各 2 个），组装格式变了，先人工核对"
        )
    fixed = escape_js(protected)
    for i, tag in enumerate(saved):
        fixed = fixed.replace(f"\x00REAL_TAG_{i}\x00", tag)
    return fixed


class ScriptCollector(HTMLParser):
    """按浏览器规则收集脚本正文与正文文字（script 是 CDATA 元素）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.scripts: list[str] = []
        self.body_text: list[str] = []
        self._in_script = False
        self._in_body = False

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._in_script = True
            self.scripts.append("")
        elif tag == "body":
            self._in_body = True

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False
        elif tag == "body":
            self._in_body = False

    def handle_data(self, data):
        if self._in_script:
            self.scripts[-1] += data
        elif self._in_body:
            self.body_text.append(data)


def check(html: str) -> list[str]:
    problems = []
    opens = len(re.findall(r"<script[\s>]", html, flags=re.I))
    closes = len(re.findall(r"</script\s*>", html, flags=re.I))
    if opens != closes:
        problems.append(f"script 开标签 {opens} 个、闭标签 {closes} 个，对不上")

    parser = ScriptCollector()
    parser.feed(html)
    if len(parser.scripts) != 2:
        problems.append(f"浏览器规则下切出 {len(parser.scripts)} 个脚本，应为 2 个（数据层 + 界面）")
    else:
        data_layer, ui = parser.scripts
        if "SNAPSHOT" not in data_layer:
            problems.append("第一个脚本里没有数据层 SNAPSHOT，可能被提前闭合")
        if ".render(" not in ui[-400:]:
            problems.append("界面脚本结尾没有 render 调用，可能被提前闭合")
        for i, body in enumerate(parser.scripts):
            for bad in ("</script", "<!--", "<script"):
                if bad in body.lower():
                    problems.append(f"第 {i + 1} 个脚本正文里还有未转义的 {bad}")
    body = "".join(parser.body_text).strip()
    if len(body) > 200:
        problems.append(f"正文里有 {len(body)} 字文字（应近乎为空），代码被当正文渲染了：{body[:120]!r}")
    return problems


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--check"]
    check_only = "--check" in sys.argv
    if len(args) != 1:
        print(__doc__)
        return 2
    path = args[0]
    html = open(path, encoding="utf-8").read()

    if not check_only:
        fixed = fix_html(html)
        if fixed != html:
            open(path, "w", encoding="utf-8").write(fixed)
            print(f"已转义修复 {path}（{len(html)} -> {len(fixed)} 字符）")
            html = fixed
        else:
            print(f"{path} 无需修复")

    problems = check(html)
    if problems:
        print("自检不过，不要推送：")
        for p in problems:
            print(" -", p)
        return 1
    print("自检通过：2 个内嵌脚本完整，正文无代码文字")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
