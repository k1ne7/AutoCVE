浏览器回归使用本地 API 替身，不启动实际任务。覆盖输入长度、非法关键词、提交中关闭、失败保留、成功及取消清空、配置回显、统计请求乱序和任务累计显示。

从 frontend 目录执行。需要已有项目依赖、Node 和带 Chromium 的 Python Playwright。

```bash
node tests/usage-ui/build.mjs
python -X utf8 -B tests/usage-ui/check.py
```

测试不会向真实服务发送请求。此测试束未加载产品样式，验证交互和数据展示，不用于视觉验收。
