# PaperSpace 交互层合并报告：把"模型实体"接进用户的拾取/悬停/拖卡/激活路径

- 工程：`C:\Users\Administrator\Doubao\chats\2026-12-23\new-chat-1\PaperSpace`
- 已确认 HEAD：**`083d2482f45d7ed2f97c5e2ab9c8bf40c0d7dee7`**
  （`feat: model entity bridge (127.0.0.1:8077) with owner colors, aim beam and selftest`，2026-12-25 14:31:24 +0800，提交号前缀 `083d248` 一致）
- 任务性质：只读分析。本报告是唯一产物，未修改任何源码。
- 源码规模：`src/` 下 14 个文件，`main.cpp` 1579 行、`scene_graph.cpp` 279 行、`entity_bridge.cpp` 411 行。

---

## 0. 一句话结论

拾取（`SceneGraph::Pick`）只有**一份**实现，但**模型实体根本没有调用它**：模型走的是
`/entity/aim {card:N}` → `ApplyEntityCommand` → `EntitySetFocus` 的**按索引直接赋值**，
几何上零校验、零射线、零遮挡。所谓"打一条自己的指向射线"其实不是射线，而是渲染阶段
`main.cpp:1521-1546` 用 `g_entity.pos` 和 `card.center + normal*0.012` 连的一条**装饰性四边形**。
所以"模型不复用我的操作逻辑"不是实现差异，而是**结构上根本没有交互层**——交互逻辑全部内联在
`wWinMain` 的帧循环里，绑死在 `g_drag` / `g_mode` / `InputMode` 这些用户专属全局量上。

---

## 1. 用户输入 → 卡片操作：完整调用链（函数 + 行号 + 状态字段 + 状态位置）

### 1.1 窗口消息层（唯一的消息入口）

| 环节 | 位置 | 改了什么状态 |
|---|---|---|
| 消息泵 | `wWinMain` `main.cpp:948-958`（`PeekMessageW` + `DispatchMessageW`） | 无 |
| 窗口过程 | `WndProc` `main.cpp:518-577` | 见下 |
| 热键 `Ctrl+Alt+Space` | `WndProc` `main.cpp:520-522` → `ToggleShell` `main.cpp:407-423` | `g_shellShown`(98)、`g_mode`(114)、`g_ptrDragHwnd`(115) |
| 拒绝激活壳 | `WndProc` `main.cpp:523-526`（`WM_MOUSEACTIVATE` → `MA_NOACTIVATE`，指针模式专用） | 无（保护前台不被抢回） |
| 滚轮 | `WndProc` `main.cpp:540-544` | 全局 `g_wheelAccum`(`main.cpp:106`) |
| ESC / 键盘 | `WndProc` `main.cpp:545-567` | 调 `ExitPointerMode`(500) / `EnterDesktopLogic`(427)；指针模式把按键 `PostTo` 给 `g_ptrKeyHwnd`(116) |
| `WM_CHAR` | `main.cpp:568-571` | 同上转发 |

**关键点：Enter / R / V 不走 `WM_KEYDOWN`**（中文输入法会吞），而是在帧循环里轮询边沿
`main.cpp:1028-1035`，落到 `g_enterKey`(101) / `g_resetKey`(102) / `g_toggleView`(103)。

### 1.2 指针 / 视角（`InputMode::Scene`）

| 环节 | 函数 | 行号 | 状态字段 |
|---|---|---|---|
| 鼠标转头 | `CrosshairInput::Poll`（`crosshair_input.cpp`）← `main.cpp:1038` | 1038-1043 | `pl.yaw`、`pl.pitch`（`Player` 结构 `main.cpp:62-66`，**栈上局部量**，`wWinMain:936`） |
| WASD/Ctrl/Alt 位移 | 内联块 `main.cpp:1046-1066` | 1066 | `pl.pos` |
| 第一/第三人称 | `main.cpp:1069-1073` | — | 全局 `g_firstPerson`(104) |
| 相机派生 | `MakeCamera(const Player&)` `main.cpp:356-368`，调用点 1088 | 1088 | 局部 `Camera cam`（`main.cpp:69-73`），**每帧栈上重建** |
| 视线方向 | `LookDir(yaw,pitch)` `main.cpp:338-341`，调用点 1090 | 1090 | 局部 `fwd3` |
| 视图投影 | `CamViewProj(cam, tanHalfX, tanHalfY)` `main.cpp:345-353`，调用点 1438 | 1438 | 全局 `viewTanHalfX`(`main.cpp:938`，滚轮改) |

### 1.3 射线拾取

- `SceneGraph::Pick(origin, dir) -> PickResult`：声明 `scene_graph.h:52`，实现 `scene_graph.cpp:230-255`。
  - 逐卡做**射线-平面求交**（`scene_graph.cpp:236-239`）+ **卡片局部 UV 判定**（`245-246`，`|u|<=1 && |v|<=1`）。
  - 返回 `PickResult{index, t, point}`（`scene_graph.h:36-40`），**按值返回，每帧局部量**（`main.cpp:1091`）。
- **用户路径有两处调用，射线构造方式不同**：
  1. 准星（屏幕正中心）：`main.cpp:1094`，射线来自 `LookDir(cam.yaw,cam.pitch)`（1090）。
  2. 场景内指针模式（系统光标）：`main.cpp:1129`，射线在 `main.cpp:1121-1127` **手写反投影**（`ndc * tanHalf` 经 `invRot`）。
- 命中后取卡：`Card* hoverCard = g_scene.At(pick.index)`，`main.cpp:1095` / `1130`。
  `At()` 返回 `std::vector<Card>` 元素的**裸指针**（`scene_graph.h:60`），见 `1.5` 的失效风险。

### 1.4 悬停（hover）

- 状态就在**每卡字段**：`Card::hover`（`scene_graph.h:31`，`0..1`）。
- 唯一写入点：`SceneGraph::Update(float dt, int hoveredIndex)` `scene_graph.cpp:219-228`（指数趋近）。
- 唯一调用点：`main.cpp:1432`，参数是 `pick.index`（指针模式下强制传 `-1`）。
- 消费：描边颜色 `main.cpp:1454`、`1466-1468`（悬停蓝 `nb`、拖动橙 `hl`），以及绘制顺序 `1498-1499`。
- 注意 `kHoverGrow = 0.0f`（`main.cpp:49`）——悬停**不放大**，所以 `hover` 目前只驱动描边，不驱动几何。

### 1.5 左键拖卡

| 环节 | 位置 | 状态 |
|---|---|---|
| 按下沿 → 建拖拽态 | `main.cpp:1309-1323` | 全局 `g_drag`（`DragState` 定义 `main.cpp:79-90`，实例 `main.cpp:96`）：`active/hwnd/startCenter/offset/pan/startYaw/startPitch/lastYaw/lastPitch/moved`；同时 `hoverCard->dragging=true`(1321) |
| 拖动中（每帧） | `main.cpp:1324-1397` | ① 卡片绕主体旋转（`1330-1337`，用 `g_drag.offset` 相对 `pl.pos`）；② 面内跟手（`1339-1364`，`wpp = 2*|depth|*tanHalfX/w`，`depth` 是卡片到相机沿 `fwd3` 的距离）；③ 超阈值判定 `kDragThreshold=0.01f`（`main.cpp:48`、`1369-1373`）；④ 写回 **`Card::center` / `pinned` / `right` / `up` / `normal`**（`1377-1393`：卡片始终面向玩家） |
| 抬起沿 | `main.cpp:1398-1417` | `c->dragging=false`；`moved==false` 视作**单击** → `EnterPointerMode(c)`（可抓卡）或 `ActivateWindow(hwnd)`（灰卡） |
| 重置布局 | `R` 键 `main.cpp:1302-1305` → `SceneGraph::ResetLayout` `scene_graph.cpp:208-217` | 清 `scale/dragging/pinned`，重排槽位 |

### 1.6 点击激活 / 进入指针模式

- `EnterPointerMode(Card*)` `main.cpp:470-498`：先 `PostMessage(WM_NULL)` 做 **UIPI 探测**，失败则 `ActivateWindow` 回退；
  成功则 `g_mode=CardPointer`(480)、`g_ptrKeyHwnd`(482)、`g_ptrLastX/Y`(483)、`g_input.Release()`(487)、`SetForegroundWindow(c->hwnd)`(492) 把**真实键盘**交给目标窗口。
- `ExitPointerMode()` `main.cpp:500-516`：补发 `WM_LBUTTONUP`(503)、`g_mode=Scene`(506)、`BringShellFront()`(509)、重新 `Capture`(510)。
- 指针模式每帧：射线 `1121-1127` → `Pick` `1129` → 拖拽锁定命中点 `1135-1145`（**内联的射线-平面求交，重复实现**）→ 卡片 UV→客户区坐标 `1151-1177` → 鼠标/滚轮转发 `1191-1281`（`ResolvePointerTarget` `main.cpp:318-333`、`PostTo` `main.cpp:301-314`）。
- `ActivateWindow(HWND)` `main.cpp:443-458`：隐藏壳、`SetForegroundWindow`、`g_appActive=true`。
- Enter 键同路径：`main.cpp:1421-1427`。

### 1.7 状态到底存在哪里

| 状态 | 位置 | 种类 |
|---|---|---|
| `pl`（主体位姿）、`cam`、`fwd3`、`pick`、`viewTanHalfX` | `wWinMain` 栈 / `main.cpp:938` | 局部 + 一个全局 |
| `g_drag`(96)、`g_mode`(114)、`g_ptrDragHwnd`(115)、`g_ptrKeyHwnd`(116)、`g_ptrLastX/Y`(117)、`g_ptrDragOff*`(118)、`g_prevLButton`(99)、`g_wheelAccum`(106)、`g_firstPerson`(104) | `main.cpp:92-119` | **全局** |
| `Center/right/up/normal/scale/hover/dragging/pinned/slot/frame/aspect` | `Card` `scene_graph.h:13-34` | **每卡** |
| `cards_`、`layoutScale_` | `SceneGraph` `scene_graph.h:66-70` | 场景成员 |

结论：**"交互状态"是全局量与每卡字段的混搭，没有载体对象**。这就是模型无法复用的根因——没有可以"传进去"的东西。

---

## 2. 模型实体这套独立代码的落点

### 2.1 数据结构与全局量

- `struct ModelEntity` `main.cpp:125-140`；实例 `g_entity` `main.cpp:141`；`EntityBridge g_entityBridge` `main.cpp:142`。
- 字段：`startPos/pos/targetPos/moveFrom`(126-129)、`moving/moveT/moveDur`(130-132)、`owner`(133)、`phase`(134)、`focusHwnd/focusIndex/focusTitle`(135-137)、`seq`(138)、`animTime`(139)。
- 协议与枚举：`EntityOwner` / `EntityPhase`（`entity_bridge.h:25-26`）、`EntityCardRef`(28-33)、`EntityCommand`(35-45)。
  **`EntityPhase::Acting` / `Blocked` / `Paused` 定义了但从未被赋值**（只有 `moving ? Moving : (focusHwnd ? Aiming : Idle)`，`main.cpp:241`、`279`）。

### 2.2 弧线插值（模型自己的"移动"）

- `EntityStartMove(target, duration)` `main.cpp:156-165`：写 `moveFrom/targetPos/moveDur/moveT/moving`，`++seq`。
- `UpdateEntity(dt)` `main.cpp:244-280`：
  - `262-278`：`t += dt/dur`，**smoothstep**（`t*t*(3-2t)`）+ **`y` 上加 `0.07*sin(pi*t)` 一条跳跃弧**（`274`）。
  - 与用户路径无任何共用：用户移动是 `pl.pos += ...`（`1062-1064`），卡片的移动是 `c->center = nc`（`1378`）。
- `ApplyEntityCommand` `main.cpp:179-242` 分发 7 种命令；`PublishEntityState` `main.cpp:282-297` 每帧发布快照。

### 2.3 "独立射线"的真实形态

**没有射线。** 分两段看：

1. **指向判定**（逻辑层）：`/entity/aim {card:N}` → `main.cpp:316-332` 入队 → `ApplyEntityCommand` `202-213` → `EntitySetFocus(c)` `main.cpp:167-177`。
   `EntitySetFocus` 只做两件事：解引用 `Card*`、**线性扫 `cards_` 把指针换算成索引**（`171-175`）。
   **不做射线、不做平面求交、不做遮挡、不做可见性检查**——只要索引合法就"指向"成功。
2. **"射线"绘制**（渲染层）：`main.cpp:1521-1546`。`start = g_entity.pos`，`end = entityFocus->center + entityFocus->normal*0.012f`（`1523-1526`），
   连一条 `halfW = 0.008f` 的四边形（`1537-1544`）。这是**装饰**，不参与任何判定。

### 2.4 与用户路径重复的几何计算（逐条对应）

| 几何量 | 用户实现 | 模型实现 | 重复情况 |
|---|---|---|---|
| 射线-平面求交 | `SceneGraph::Pick` `scene_graph.cpp:236-239` | — | 模型**缺失** |
| 单卡平面求交（拖拽锁定） | 内联 `main.cpp:1138-1144` | — | **Pick 的第二份**（同一公式：`den` + `t=(center-origin)·n/den`） |
| 世界点 → 卡片归一化 UV | `Pick` `scene_graph.cpp:245-246`（−1..1） | — | 指针模式再写一遍 `main.cpp:1155-1159`（0..1）→ **2 份** |
| 卡片基 → 世界点（含 standoff） | `Corners` `scene_graph.cpp:257-270`（仅 ±half） | `ApplyEntityCommand` `main.cpp:189-194`：`center + normal*standoff + right*(u*2*halfW*s) + up*(v*2*halfH*s)` | **模型独有的一份**，与 `Corners` 同构但独立 |
| 卡片朝向基重建（面向玩家） | `main.cpp:1381-1393`（拖卡后重算 `right/up/normal`） | `main.cpp:189-194` 只读不建 | 若模型也要"转向"，将出现第三份 |
| `Card*` ↔ 索引解析 | `SceneGraph::Find` `scene_graph.cpp:272-277` / `At` `scene_graph.h:60` | `EntitySetFocus` `main.cpp:171-175`、`UpdateEntity` `main.cpp:257-259`、`PublishEntityState` `main.cpp:285-292` | **4 份** |
| 悬停状态 | `Card::hover` + `SceneGraph::Update` `scene_graph.cpp:219-228` | `g_entity.focusHwnd` + 独立描边分支 `main.cpp:1453-1469`（`entityFocused`，带 `sin` 呼吸） | **两套并行的"高亮"状态机** |

**回答"同一段 raycast 是否存在两份实现"：** 不。
`SceneGraph::Pick` 只有一份（`scene_graph.cpp:230`，全工程仅被 `main.cpp:1094` 和 `main.cpp:1129` 调用）；
但**射线构造有两份**（`LookDir` `338-341` vs 手写反投影 `1124-1127`）、**平面求交有两份**（`Pick` vs `1138-1144`）、
**卡片基运算有三份**（`Pick` / `1155-1159` / `189-194`）。而模型路径**一份都没用**。

### 2.5 顺带记录的两个隐患（改造时应一并对齐）

1. **裸指针穿帧**：`Card*` 指向 `std::vector<Card>`（`scene_graph.h:69`），而 `Sync` 会 `erase`（`scene_graph.cpp:141-147`）/`push_back`（`201`）→ 指针可能悬空。用户侧靠"每帧重取"（`1325` `g_scene.Find`）规避；`EntitySetFocus` 存的是 `HWND`（较安全），但 `entityFocus` 也是每帧重取（`1443`）。合并后应统一用 **`HWND` + 每帧索引刷新**，不再存 `Card*`。
2. **索引会漂移**：`Sync` 给旧卡 `slot += nLive`（`scene_graph.cpp:180`）且新卡插最前，`focusIndex` 必须每帧重算（`UpdateEntity` `257-259` 已经在这么做）——这说明"索引"不是稳定标识，**合并层的对外标识必须用 `HWND`**。

---

## 3. 合并方案：输入源无关的交互层（`Interactor`）

### 3.1 设计原则（三条，缺一条就会退回现状）

1. **一切输入先归约成世界空间射线**。准星、系统光标、模型意图，三者在进入交互层前必须都是
   `{origin, dir}`。模型的"我想操作 3 号卡"必须先变成"从 `g_entity.pos` 指向 3 号卡的射线"，
   再由 `Pick` 决定命中谁——**意图不能直接指定命中结果**。
2. **卡片写入只有一个闸门**。`Card::center/scale/pinned/hover` 不许再被任何 `main.cpp` 内联代码直接赋值，
   必须经 `SceneGraph::TrySetXxx(index, value, CardClaim)`。
3. **抢占是单向的**。`Model → User` 允许，`User → Model` 永久拒绝；拒绝要留日志、要能把模型置为 `Blocked`。

### 3.2 新增文件与类型（可直接照写）

`src/interactor.h`：

```cpp
#pragma once
#include <windows.h>
#include <DirectXMath.h>
#include "scene_graph.h"

namespace ps {

enum class PointerId : unsigned char { User = 0, Model = 1 };
enum class CardClaim : unsigned char { Free = 0, User = 1, Model = 2 };   // 放进 scene_graph.h 更好

// 任何输入源的统一形态：世界空间射线 + 按钮边沿 + 像素位移
struct PointerSample {
    PointerId         id = PointerId::User;
    bool              valid = false;          // false = 本帧不参与（壳隐藏 / 指针模式转发中 / --entity-selftest）
    DirectX::XMFLOAT3 origin{};
    DirectX::XMFLOAT3 dir{};                  // 必须归一化
    float             dxPixels = 0.0f;        // 仅 User：本帧鼠标位移（拖卡 wpp 换算）
    float             dyPixels = 0.0f;
    int               wheelDelta = 0;
    bool              lmbDown = false;
    bool              lmbPressed = false;     // 边沿由采样器维护，交互层不再碰 g_prevLButton
    bool              lmbReleased = false;
    bool              rmbDown = false;
    bool              activatePressed = false;// 用户 Enter / 模型 /entity/click
};

// 每帧帧上下文：把原来散在 wWinMain 里的量显式传进来
struct FrameContext {
    DirectX::XMFLOAT3 playerPos{};            // 用户拖卡的旋转锚点
    DirectX::XMFLOAT3 entityPos{};            // 模型拖卡的旋转锚点
    Camera            cam{};                  // 复用 main.cpp:69-73 的 Camera（需提到头文件）
    float             tanHalfX = 0.5f;
    int               vpW = 0, vpH = 0;
    float             dt = 0.0f;
    bool              pointerForwarding = false;   // InputMode::CardPointer
};

class PointerSource {                          // 输入源接口
public:
    virtual ~PointerSource() = default;
    virtual PointerId      Id() const = 0;
    virtual const wchar_t* Name() const = 0;
    virtual bool           Sample(const FrameContext& fc, PointerSample& out) = 0;
};

// 拖拽态：取代全局 g_drag（main.cpp:79-90），增加 owner 与驱动方式
struct Grab {
    enum class Drive : unsigned char { None, MouseDelta, RayFollow };
    CardClaim         owner = CardClaim::Free;
    Drive             drive = Drive::None;
    HWND              hwnd = nullptr;
    int               index = -1;
    DirectX::XMFLOAT3 anchor{};        // 用户=playerPos，模型=entityPos
    DirectX::XMFLOAT3 startCenter{};
    DirectX::XMFLOAT3 offset{};        // startCenter - anchor
    DirectX::XMFLOAT3 pan{};
    float             startYaw = 0, startPitch = 0, lastYaw = 0, lastPitch = 0;
    bool              moved = false;
};

struct InteractionResult {
    int  hoverIndex[2] = {-1, -1};     // [User, Model]
    int  focusIndex   = -1;            // 生效焦点：User 优先
    int  activeIndex  = -1;            // 指针模式/激活目标
    bool userDragging = false;
    bool modelBlocked = false;         // -> EntityPhase::Blocked
    uint64_t pickCount[2] = {0, 0};    // 验收用：两源各自走了多少次 Pick
};

class Interactor {
public:
    void BeginFrame(const FrameContext& fc);
    // 唯一的交互入口。调用顺序固定 User → Model（顺序即仲裁，不引入额外优先级表）
    bool Submit(const PointerSample& s, SceneGraph& scene);
    void EndFrame(SceneGraph& scene);   // 结算 hover 动画；全工程唯一调 SceneGraph::Update 的地方
    void RequestActivate(int index);    // Enter / /entity/click
    void RequestReset();                // R

    const InteractionResult& Result() const { return result_; }
    const Grab&              CurrentGrab() const { return grab_; }
private:
    bool ResolveHover(const PointerSample&, SceneGraph&, int& outIndex) const;
    void ApplyPress(const PointerSample&, SceneGraph&);
    void ApplyDrag(const PointerSample&, SceneGraph&);
    void ApplyRelease(const PointerSample&, SceneGraph&);
    FrameContext       fc_{};
    Grab               grab_{};
    InteractionResult  result_{};
    int                hover_[2] = {-1, -1};
};

}  // namespace ps
```

`src/interaction_math.h`（几何原语，纯函数，两个源共用）：

```cpp
namespace ps {
// 屏幕像素 → 世界射线；准星 = (vpW/2, vpH/2)。取代 main.cpp:1090 与 1121-1127 两份构造
PointerSample MakeScreenRay(const Camera& cam, float tanHalfX, int px, int py, int vpW, int vpH, PointerId id);

// 单卡射线-平面求交：Pick 的内部原语外提。取代 main.cpp:1138-1144 的内联副本
bool RayPlaneHit(const Card& c, const DirectX::XMFLOAT3& origin, const DirectX::XMFLOAT3& dir,
                 DirectX::XMFLOAT3& outPoint, float& outT);

// 世界点 → 卡片归一化坐标（u,v ∈ [-1,1]）。取代 scene_graph.cpp:245-246 与 main.cpp:1155-1159
bool CardLocalUv(const Card& c, const DirectX::XMFLOAT3& p, float& u, float& v);

// 卡片基 + 归一化偏移 + 法向 standoff → 世界点。取代 main.cpp:189-194（MoveToCard 专用几何）
DirectX::XMFLOAT3 CardAnchor(const Card& c, float u, float v, float standoff);
}
```

`SceneGraph` 新增（`scene_graph.h`）：

```cpp
// Card 内新增一个字段：
CardClaim claim = CardClaim::Free;

// 单向抢占：User 永远可抢（含从 Model 抢）；Model 在 User 持有时返回 false
bool  TryClaim(int index, CardClaim who);
void  Release(int index, CardClaim who);          // 只允许持有者释放
CardClaim ClaimOf(int index) const;

// 唯一写入口：内部先校验 claim，不匹配直接 false（并在 interactor 层打日志）
bool  TrySetCenter(int index, const DirectX::XMFLOAT3& center, CardClaim who);
bool  TrySetScale (int index, float scale, CardClaim who);
bool  TrySetOrientation(int index, const DirectX::XMFLOAT3& right,
                        const DirectX::XMFLOAT3& up, const DirectX::XMFLOAT3& normal, CardClaim who);
bool  TrySetHover(int index, float hover);        // 仅 Interactor::EndFrame 调用
```

### 3.3 状态迁移清单（全局 → 交互对象）

| 现在（`main.cpp`） | 迁到 | 说明 |
|---|---|---|
| `g_drag`(96) `DragState`(79-90) | `Interactor::grab_`（`Grab`） | 增加 `owner`/`drive`/`index`，删 `startYaw/lastYaw` 之外的用户专属假设 |
| `g_mode`(113-114) | `Interactor` 内部 + `InteractionResult` 只读暴露 | 渲染层只读，不再写 |
| `g_prevLButton`(99)、`g_enterKey`(101)、`g_resetKey`(102)、`g_wheelAccum`(106) | `UserPointerSource` 内部边沿 + `PointerSample` | 边沿只算一次，模型源也走同一字段 |
| `g_ptrDragHwnd`(115)、`g_ptrKeyHwnd`(116)、`g_ptrLastX/Y`(117)、`g_ptrDragOffX/Y`(118) | `Interactor` 的 `PointerForward_` 子结构 | 属"用户指针转发"，不属实体；模型不需要 |
| `ModelEntity::focusHwnd/focusIndex/focusTitle`(135-137) | 删除；改由 `Result().hoverIndex[Model]` 派生 | 消除 4 份索引解析 |
| `ModelEntity::moveFrom/moveT/moveDur`(128-132) | 保留但**降级为纯渲染平滑**（不再改交互状态） | 目标点由 `CardAnchor()` 算，不再自己算 |
| `pl`(936)、`cam`(1088)、`viewTanHalfX`(938) | 仍在 `wWinMain`，但每帧经 `FrameContext` 传入 | 不强搬，减少 diff |

### 3.4 模型命令队列如何汇入

`EntityBridge` 的队列不动（`entity_bridge.cpp:214-225`，渲染线程 `PopCommand` 在 `main.cpp:987-992` 排空）。
变的是 `ApplyEntityCommand` 的**产出**：从"直接改坐标/焦点"改为"填模型意图"。

```cpp
// main.cpp 里 ModelEntity 新增（替代 focusHwnd/focusIndex）
struct ModelIntent {
    int   card = -1;            // 目标卡（-1 = 无）
    float u = 0.0f, v = 0.0f;   // 卡片内归一化偏移
    float standoff = 0.42f;
    bool  wantsClick = false;   // /entity/click 置位，交互层消费后清除
    bool  clear = false;        // /entity/aim -1 清除
};
```

`ModelPointerSource::Sample()` 的语义（这是"复用"的关键）：

```cpp
bool ModelPointerSource::Sample(const FrameContext& fc, PointerSample& out) {
    if (g_entity.owner == EntityOwner::None) return false;   // 无主实体不参与
    if (g_entity.intent.card < 0) return false;
    const Card* c = scene.At(g_entity.intent.card);
    if (!c) return false;
    const XMFLOAT3 aimPt = CardAnchor(*c, g_entity.intent.u, g_entity.intent.v, g_entity.intent.standoff);
    out.id      = PointerId::Model;
    out.origin  = fc.entityPos;                       // 模型自己的眼睛 = 体位置
    out.dir     = Normalize(aimPt - out.origin);      // 意图 → 射线
    out.lmbDown = g_entity.intent.wantsClick;         // 期望手势
    out.lmbPressed = out.lmbDown && !prevDown_;
    out.valid   = true;
    return true;
}
```

于是模型的"指向"由 `Interactor` 内的 `Pick(origin, dir)` 决定：
**如果射线被更近的卡挡住，命中就不是目标卡 → 模型自然拿不到 hover，`phase` 落 `idle`**。
这正是用户路径的行为，一行特判都不需要。

### 3.5 改造顺序（每一步都可单独提交、可回滚）

> 原则：**先做等价重构（行为不变、日志不变），再改行为**。前 2 步是纯机械搬移，风险最低。

1. **抽几何原语**（`interaction_math.h/.cpp`）：实现 `MakeScreenRay` / `RayPlaneHit` / `CardLocalUv` / `CardAnchor`，
   把 `main.cpp:1121-1127`、`1138-1144`、`1155-1159`、`189-194` 改为调用。
   *验收*：指针模式日志里的 `client=(x,y)` 与重构前逐像素一致（同一次鼠标轨迹开两次日志对比）。
2. **抽 `Interactor` 骨架，只接管 hover + Pick**：`Submit()` 内部调 `Pick`，`EndFrame()` 调 `SceneGraph::Update`；
   `main.cpp:1094`/`1129`/`1432` 三点改为经 `Interactor`。用户拖卡逻辑**先原样留在 `main.cpp`**（只读 `Result().hoverIndex[User]`）。
   *验收*：`main.cpp` 中 `g_scene.Update(` 的调用点由 **2** 处（`1227`、`1432`）变为 **0** 处，全部收敛到 `interactor.cpp` 的 `EndFrame`；悬停描边行为不变。
3. **加 `CardClaim` + `TrySetXxx` 闸门**，把 `main.cpp:1268`（缩放）、`1378-1393`（拖卡写回）改为经闸门，
   **此时 `who` 一律传 `CardClaim::User`**。模型仍是老代码，所以本步不改变任何可见行为。
   *验收*：全工程 `c->center =` / `c->scale =` 直接赋值归零（只剩 `scene_graph.cpp` 内部）。
4. **`g_drag` → `Grab`**，用户拖动改为 `Submit(userSample)`（`drive = MouseDelta`），删 `DragState`。
   *验收*：拖卡日志 `[drag] center=(...)` 数值与第 3 步完全一致。
5. **模型改为 `ModelPointerSource`**：`ApplyEntityCommand` 只填 `ModelIntent`；删 `EntitySetFocus` 与 `UpdateEntity` 里的 `focus*` 维护
   （`main.cpp:167-177`、`247-261`）。模型 hover 走 `Pick`。
   *验收*：`/entity/aim` 到一张被遮挡的卡时 `focused_card == -1`（现在会错误地返回那张卡）。
6. **模型"移动"改为 `Grab(drive = RayFollow)`**：目标点 = `CardAnchor(card, u, v, standoff)`，逐帧把 `pos` 拉向目标（保留 smoothstep 只做视觉平滑），
   删 `EntityStartMove`（`156-165`）里的 `moveFrom/targetPos` 交互语义与 `main.cpp:189-197` 的 clamp。
   *验收*：模型停点的 `pos` 与 `CardAnchor` 输出差值 < 1e-4，且 `standoff` 变化时停点跟着变。
7. **渲染收敛**：删 `entityFocus`（`main.cpp:1443`）与 `entityFocused` 分支（`1453-1469`），
   描边统一读 `Result()`；beam（`1521-1546`）改为"实体 pos → `Pick` 命中点 `pick.point`"，
   于是"指向射线"和"拾取射线"终于**同一条**。
   *验收*：遮挡时 beam 长度变短（终点是命中的前卡，而不是被指定的后卡）。

### 3.6 结构上保证"模型的意图不会覆盖用户正在拖的卡"

四层保险，任意一层单独失效都不会造成覆盖：

1. **单一写闸门**：`Card::center` 只可能被 `SceneGraph::TrySetCenter` 写，它先查 `claim`。
   模型路径（`ModelPointerSource` → `ApplyDrag`）的 `who = Model`，持卡时被拒。
2. **单向抢占**：`TryClaim(i, User)` 无条件成功（可从 `Model` 抢）；`TryClaim(i, Model)` 在 `claim == User` 时返回 `false`。
   用户按下沿（`ApplyPress`）立即 `TryClaim(User)`，抬起才 `Release`——**整个拖动期间模型没有任何可写窗口**。
3. **提交顺序即仲裁**：`BeginFrame` 后固定 `Submit(user)` → `Submit(model)`。用户先写，模型后写且被闸门拒。
   这不是约定，是 `Interactor::EndFrame` 前唯一的两处 `Submit` 调用点顺序（可用 `grep -n 'Submit(' src/main.cpp` 校验恰好 2 行且 User 在前）。
4. **模型被拒不是丢弃而是显式降级**：`TrySetCenter` 返回 `false` 时置 `result_.modelBlocked = true`，
   `PublishEntityState` 把它映射到 **`EntityPhase::Blocked`**（`entity_bridge.h:26` 已定义、当前从未使用）。
   外部控制端 `GET /entity/state` 能看到 `"phase":"blocked"`，从而知道"卡被用户占着"，而不是静默失败。

---

## 4. 最小验收判据（全部二值化：是 / 否）

改造时必须落地的日志（否则无法证伪）：

```cpp
// interactor.cpp
Logf(L"[pick] src=%s card=%d t=%.3f", s.Name(), pick.index, pick.t);
Logf(L"[hover] card=%d by=%s", idx, s.Name());
Logf(L"[claim] hold card=%d by=%s", i, who);
Logf(L"[claim] deny card=%d by=%s reason=user-held", i, who);
Logf(L"[drag] center=(%.3f, %.3f, %.3f) by=%s", x, y, z, s.Name());
```

| # | 判据（可观测） | 二值 |
|---|---|---|
| **A** | `paperspace.log` 中同时存在 `[pick] src=user` 与 `[pick] src=model`，且**两者都由 `Interactor::Submit` 同一处 `Logf` 打印**（行格式相同） | 是 = 模型真的走同一条拾取 |
| **B** | 代码事实：`SceneGraph::Pick(` 的调用点全工程恰好 **1** 处，且位于 `interactor.cpp` | 是/否 |
| **C** | 代码事实：`grep -c 'g_drag\b' src/` == 0；`grep -c 'EntityStartMove\|EntitySetFocus' src/main.cpp` == 0；`grep -c 'g_scene.Update(' src/main.cpp` == 0（全部收敛到 `interactor.cpp`，改造前为 `1227`+`1432` 两处） | 是/否 |
| **D** | 构造遮挡：让模型 aim 到 3 号卡，但在视线路径上放一张更近的 1 号卡 → `GET /entity/state` 的 `focused_card` 必须为 `-1`、`phase` 为 `"idle"`；移开遮挡后变 `3`/`"aiming"` | 是 = 指向由几何决定，而非按索引赋值 |
| **E** | 用户按住拖动卡 A 的全过程中 `POST /entity/move {"card":A,...}`：日志出现 `[claim] deny card=A by=model reason=user-held`；`/entity/state` 的 `phase` 为 `"blocked"`；同时段 A 的 `cards[i].pos` 每帧等于 `[drag] center=`（逐分量 \|Δ\| < 1e-3） | 是 = 模型不能覆盖用户拖动 |
| **F** | 模型触发 `activate` 时打印的日志与用户按 Enter 触发的是**同一条语句**（`main.cpp:494` 的 `[pointer] enter card hwnd=%p ...`，前缀与字段完全一致），日志中不存在第二套 `[entity] enter/activate` 文案 | 是 = 激活同路径 |
| **G** | 悬停动画：任意时刻 `[hover] card=N by=user` 与 `[hover] card=M by=model` 可同时存在，且屏幕描边**两条同时显示**（用户蓝 `nb`、模型 owner 色）；`entityFocused` 变量在源码中已不存在 | 是 = 悬停状态机合一，而非互斥的两套 |

A/B/C/G 是结构判据（源码静态可判），D/E/F 是运行时判据（一次 HTTP 调用 + 一次拖卡即可复现）。
七条全"是"才算合并完成；任何一条为"否"说明还存在并行实现。

---

## 5. 结论

1. **根因不是"模型代码写得不合群"，而是工程里不存在交互层**：拾取/悬停/拖卡/激活全部内联在
   `wWinMain` 帧循环（`main.cpp:1087-1432`），状态散在 9 个全局量（`main.cpp:92-119`）与
   每卡字段（`scene_graph.h:13-34`）之间，没有任何对象可以被"传进去复用"。
2. **模型路径的"指向"不是射线，是按索引直接赋值**：`/entity/aim` → `EntitySetFocus`（`main.cpp:167-177`）
   → 渲染期连一条装饰四边形（`main.cpp:1521-1546`）。因此它与用户唯一共用的东西是 `Card` 结构体本身，
   拾取函数 `SceneGraph::Pick`（`scene_graph.cpp:230-255`）**一次都没被它调用**。
3. **改造第一步是"抽几何原语"而不是"抽 Interactor"**：先把 `MakeScreenRay` / `RayPlaneHit` / `CardLocalUv` / `CardAnchor`
   四个纯函数落地，把现有 4 份重复的卡片基/反投影运算（`1121-1127`、`1138-1144`、`1155-1159`、`189-194`）收成 1 份。
   这一步零行为变化，却能立刻让"模型也能算"成为可能；直接从 `Interactor` 类动手会同时改结构 + 几何，无法定位回归。
4. **"模型不能抢用户的卡"必须靠类型与闸门保证，不能靠调用顺序约定**：`CardClaim` 单向抢占 +
   `SceneGraph::TrySetCenter/Scale/Orientation` 单一写入口 + 被拒时映射到已存在但从未使用的
   `EntityPhase::Blocked`（`entity_bridge.h:26`）。顺序只是第四层保险。
5. **验收必须能证伪**：`[pick] src=%s`、`[claim] deny ... reason=user-held`、`[hover] by=%s` 三条日志
   加上"`SceneGraph::Pick` 调用点恰好 1 处"这条静态事实，就足以把"看起来对了"排除掉；
   本报告第 4 节 A–G 七条全部可写成是/否。
