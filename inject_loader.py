"""把「云端加载器」注入分享页：打开时拉取 GitHub 上的最新票价页整页替换。

- 数据源：raw.githubusercontent.com 优先，fastly.jsdelivr.net 备用（都允许跨域）。
- 每次加时间戳绕过缓存（raw 5 分钟、jsdelivr 更长）。
- 任一源拿到含「数据抓取」标记且体积正常的 HTML 才替换，避免把错误页写进去。
- 两个源都失败：保留静态兜底内容（页面本身），并在顶部提示一次，不白屏。
- 本脚本幂等：重复运行不会重复注入。
"""
from __future__ import annotations

import sys
from pathlib import Path

from ticket_monitor.show import load_show

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "reports" / "share" / "index.html"
MARK = "<!-- CLOUD_LOADER_V1 -->"

SHOW = load_show()
REPO = SHOW.gh_slug
BRANCH = SHOW.gh_branch

LOADER = MARK + """
<script>
(function(){
  var SRC = [
    'https://raw.githubusercontent.com/' + REPO + '/' + BRANCH + '/site/index.html',
    'https://fastly.jsdelivr.net/gh/' + REPO + '@' + BRANCH + '/site/index.html'
  ];
  var done = false;
  function warn(msg){
    if(document.getElementById('cloud-loader-warn')) return;
    var d=document.createElement('div');
    d.id='cloud-loader-warn';
    d.style.cssText='max-width:960px;margin:0 auto;padding:8px 14px;background:#fff7e6;color:#8a5a00;font-size:13px;border-bottom:1px solid #ffe0a3';
    d.textContent=msg;
    var b=document.body;
    if(b && b.firstChild) b.insertBefore(d,b.firstChild); else if(b) b.appendChild(d);
  }
  function tryNext(i){
    if(i>=SRC.length || done){
      if(!done) warn('实时数据暂不可用，当前显示上次缓存的页面。');
      return;
    }
    var url=SRC[i]+'?t='+Date.now();
    try{
      fetch(url,{cache:'no-store'}).then(function(r){
        if(!r.ok) throw new Error('HTTP '+r.status);
        return r.text();
      }).then(function(html){
        if(done) return;
        if(html.indexOf('数据抓取')<0 || html.length<100000) throw new Error('页面不完整');
        done=true;
        document.open();
        document.write(html);
        document.close();
      }).catch(function(){ tryNext(i+1); });
    }catch(e){ tryNext(i+1); }
  }
  tryNext(0);
})();
</script>
"""


def inject(path: Path = TARGET) -> None:
    s = path.read_text(encoding="utf-8")
    if MARK in s:
        print("已注入，跳过")
        return
    if "</body>" not in s:
        raise RuntimeError("页面缺少 </body>，无法注入")
    s = s.replace("</body>", LOADER + "\n</body>", 1)
    path.write_text(s, encoding="utf-8")
    print(f"已注入加载器：{path}（{len(s)} 字符）")


if __name__ == "__main__":
    inject(Path(sys.argv[1]) if len(sys.argv) > 1 else TARGET)
