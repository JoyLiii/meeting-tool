"""公司小程式版：在公司的會議電腦上跑的版本。

收音、切句在這台電腦做；語音辨識和分析送到公司自己的模型服務（OpenAI 相容的 LiteLLM gateway，用金鑰），
不會連到 Claude。啟動方式只有一個：desk-start.cmd（它用 .venv 裡的 Python 執行 -m meeting_tool.desk）。

這個檔只放說明，不匯入任何東西：家用版載入 meeting_tool.desk.config（擋 Claude 的那道門）時，
不會連帶載入連網、辨識、分析的程式。各模組共用的東西在 shared.py。
"""
