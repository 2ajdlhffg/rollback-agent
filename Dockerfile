# 可复现运行环境构建文件（组委会指定格式公布后按其基础镜像调整）
FROM python:3.12-slim
WORKDIR /workspace/agent
COPY . /workspace/agent
RUN chmod +x install.sh start_model.sh run_agent.sh agent deploy/start_model.sh && ./install.sh
# 模型服务需GPU/InfiniLM，运行时以MODEL_PATH挂载指定模型后 ./start_model.sh --daemon
ENTRYPOINT ["./run_agent.sh"]
