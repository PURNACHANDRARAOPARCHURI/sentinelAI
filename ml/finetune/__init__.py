"""Fine-tuning of the two Hugging Face models SentinelAI serves (run on Kaggle, see ml/kaggle/).

* embed  - BAAI/bge-small-en-v1.5 -> sentinel-bge-small (RAG agent: policy search + case memory), ONNX
* llm    - Qwen3-4B-Instruct-2507 -> sentinel-qwen3-4b (QLoRA, explanations), GGUF for llama.cpp

Training data comes from the SAME code paths the API runs (synth_upi -> features -> agents -> stacker ->
explain.build_context), so what the models learn is what they will see in production.
"""
