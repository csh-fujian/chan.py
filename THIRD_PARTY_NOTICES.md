# 第三方许可声明 / Third-Party Notices

本文件列出本项目**移植或参考的第三方源代码**及其许可信息。本项目自身代码以仓库根目录的 `LICENSE`（MIT License, Copyright (c) 2022 Memos）发布；下列第三方内容仍受其各自许可条款约束。

## 适用范围

本项目的通知渠道（Notification Channel）协议实现，包括飞书（Feishu）、钉钉（DingTalk）与电子邮件（Email）渠道的移植/适配代码，参考并部分移植自 `daily_stock_analysis` 项目。上述渠道代码已实现于 `WebAPI/notify/channels` 目录；本文件即为覆盖该部分实现及其后续移植所保留的署名与许可声明。

企业微信（WeCom）相关能力使用本仓库既有的官方 SDK 集成，未移植自 `daily_stock_analysis`，不在本声明范围内。

移植或改写自第三方的代码文件，其版权与许可声明均予保留；每个移植文件头部须注明来源项目、上游修订版本与 MIT 许可声明。

---

## daily_stock_analysis

- **来源项目**：`daily_stock_analysis`
- **上游仓库**：https://github.com/ZhuLinsen/daily_stock_analysis （`git@github.com:ZhuLinsen/daily_stock_analysis.git`）
- **参考修订**：`43857c4`（`43857c473051c23924d55de2addda637c199646a`）
- **版权**：Copyright (c) 2026 ZhuLinsen
- **许可**：MIT License
- **使用方式**：部分移植 / 参考其 `src/notification_sender/` 中 Feishu、DingTalk、Email 发送器的协议细节（签名、消息体格式、限流规则）；对应实现位于 `WebAPI/notify/channels/`。

```
MIT License

Copyright (c) 2026 ZhuLinsen

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 维护说明

- 新增第三方代码或依赖时，应在本文件中追加对应条目，并完整保留其版权与许可声明。
- 若后续渠道代码与原始实现差异较大（仅作协议参考），可相应调整「使用方式」的描述，但 MIT 许可要求保留的版权与许可声明不得删除。
