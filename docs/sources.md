# Agent-Cobra Sources

## Background Reading

- [Building Effective Agents](https://www.anthropic.com/research/building-effective-agents#what-are-agents) 
  - Start with “What are agents?” to understand how agents choose their next steps and how that differs from a fixed workflow.
- [Introducing the Model Context Protocol](https://www.anthropic.com/news/model-context-protocol) 
  - An introduction to MCP and how it connects AI applications to tools and data sources.
- [The Big LLM Architecture Comparison](https://magazine.sebastianraschka.com/p/the-big-llm-architecture-comparison)
  - Read section 6 for dense and mixture-of-experts (MoE) models.
- [Agents Course Hugging Face](https://huggingface.co/learn/agents-course/unit1/introduction?utm_source=chatgpt.com)
  - Unit 1

## Local Model Selection

| Model | Architecture | Total parameters | Active per token | Ollama download |
|---|---|---:|---:|---:|
| [`qwen3-coder:30b`](https://ollama.com/library/qwen3-coder:30b) | MoE | 30.5B | 3.3B | 19 GB |
| [`devstral-small-2:24b`](https://ollama.com/library/devstral-small-2:24b) | Dense | 24B | Dense feed-forward layers | 15 GB |
| [`gpt-oss:20b`](https://ollama.com/library/gpt-oss:20b) | MoE | 21B | 3.6B | 14 GB |

- **Qwen3-Coder 30B** is our starting point because we’ve already worked with Qwen3-0.6B.
- **Devstral Small 2** is our main alternative for repository exploration and multi-file edits. Mistral reports 68% on [SWE-bench Verified](https://mistral.ai/news/devstral-2-vibe-cli/).
- **GPT-OSS 20B** has the smallest download of the three and lets us test low, medium, and high reasoning effort.