# GridWorld · 尤诺 V5

![同机位对比，左侧为原版，右侧为 V5](compare.png)

[Blender 5.3 可编辑工程](Iuno-V5.blend) · [GridWorld 使用的 GLB](../../../apps/web/public/gridworld/iuno-chibi.glb)

左侧为原版，右侧为 V5。精修了脸颊轮廓、蓝金眼绣、分层刘海、双马尾和制服褶皱。对比图使用 Blender 灯光，网页的明暗和色泽会随关卡布光变化。

## 编辑和播放

工程包含 70 个角色部件、两张内嵌法线贴图和 15 根骨骼。默认播放待机动作。在大纲视图中选中骨架 `Iuno`，打开动作编辑器即可选择 `Idle`、`Walk`、`TurnLeft`、`TurnRight`、`PickUp` 或 `OpenDoor`。

网页模型按材质合并为 11 个网格，保留原始动作的关键帧、时间和静止根骨骼。编辑后请核对动作名、权重和材质，再替换网页模型。从仓库根目录运行以下检查。

```sh
python scripts/check_blender_iuno.py apps/web/public/gridworld/iuno-chibi.glb
```

体积从 2,112,552 字节增至 4,643,180 字节。刘海和发帽之间保留了遮挡接缝的内部交叠。
