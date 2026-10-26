# 美术参考与许可证

## 凯尔希矢量轮廓（2026-10-26）

运行时画面上没有任何人物图片：`botheart/web/static/story-art.js` 只按成长阶段绘制
`botheart/web/static/kaltsit-paths.js` 里的矢量轮廓（E0 / E2 两套），轮廓按阶段放大、
加深、从“成形中”过渡到“站定”。画面不发起任何图片请求，也不存在外链资源。

`kaltsit-paths.js` 由 `scripts/trace_kaltsit.py` 从官方立绘离线描形生成：先做 alpha
阈值化 + 形态学闭合，再自己实现 marching squares 取等值线、Douglas–Peucker 抽稀、
Zhang–Suen 细化取中轴，最后按明度分色阶（6 阶）并保留若干细节线。产物是路径字符串
（`Path2D` 数据），不是位图；原始立绘与中间裁切图只存在于本地 `.tmp/`，不入库、不分发。

凯尔希（Kal'tsit）及其形象版权归 Hypergryph（上海鹰角网络科技有限公司）所有，
参考来源为 PRTS 玩家 wiki 的官方立绘文件。本项目只把官方立绘当作**离线描形的参考**，
在本仓库中保存的是描出的轮廓路径，原始美术资源既不随仓库分发，也不会被页面加载。

- E0 参考（仅描形用）：https://media.prts.wiki/7/72/立绘_凯尔希_1.png
- E2 参考（仅描形用）：https://media.prts.wiki/6/65/立绘_凯尔希_2.png
- 版权：© Hypergryph / 明日方舟（Arknights）。非官方、非商业用途。
- 若权利人要求，删除 `botheart/web/static/kaltsit-paths.js` 与 `scripts/trace_kaltsit.py`
  即可让画面回到无人物的纯几何状态，不涉及任何其它资产。

### 仓库内的产物

| 文件 | 内容 | 说明 |
| --- | --- | --- |
| `botheart/web/static/kaltsit-paths.js` | E0 / E2 轮廓路径 + 元数据 | 唯一的“人物美术”文件，纯路径数据，无像素 |
| `scripts/trace_kaltsit.py` | 描形脚本 | 输入原始立绘，输出上面的路径文件；不参与运行时 |

描形参数（裁切范围、色阶、抽稀容差）写在 `scripts/trace_kaltsit.py` 顶部，改动后重新
生成路径文件即可，页面侧不需要任何调整。授权不明的美术资源不得进入本仓库；任何新素材
都要在这里登记来源、用途与许可证状态。
