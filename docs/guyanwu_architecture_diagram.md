```mermaid
---
title: System Architecture of Gu Yanwu Digital Human
---
%%{init: {"themeCSS": ".flowchartTitleText, .titleText { font-size: 30px !important; font-weight: 700 !important; }"}}%%
flowchart TB
 subgraph CLIENT["<i class=fa style=font-size:18px;></i> Client Layer"]
    direction LR
        MIC@{ label: "<i class=\"fa fa-microphone\" style=\"font-size:22px; color:#2980B9\"></i> <b>Windows Mic App (GuyanwuMic)</b><br>• C# / .NET 8 WinForms<br>• Silero VAD v5 (Client-side)<br>• Auto Turn-Taking &amp Barge-In<br>• Directional Microphone" }
        UE@{ label: "<i class=\"fa fa-cube\" style=\"font-size:22px; color:#2980B9\"></i> <b>UE 3D Digital Human</b><br>• Unreal Engine + Oculus Lipsync Plugin<br>• Subtitle &amp Audio Renderer" }
  end
 subgraph GATEWAY_LAYER["Central Management Layer"]
        GATEWAY@{ label: "<i class=\"fa fa-network-wired\" style=\"font-size:26px; color:#D68910\"></i><br><b>Central Gateway Hub (FastAPI Container)</b><br>---------------------------------------------------------<br>• <i>Session Management:</i> 6-Turn Sliding Window Memory &amp Summarization<br>• <i>Query Routing (3-Tier):</i> Keyword Fast-Path → Embedding Semantic Router → LLM Classifier Fallback<br>• <i>Orchestration:</i> Persona Prompting, RAG Pipeline <b>or</b> Live Web Search<br>• <i>Bilingual:</i> Script-Based Language Detection → Chinese/English Persona &amp Reply<br>• <i>Output Guardrail:</i> Language-Matched Filter (Pure-Chinese for zh) &amp Markdown Stripping" }
  end
 subgraph SPEECH["<i class=fa style=font-size:18px;></i> Speech Subsystem"]
    direction TB
        STT@{ label: "<i class=\"fa fa-file-audio\" style=\"font-size:22px; color:#16A085\"></i> <b>STT Engine</b><br>FireRedASR2-LLM (Qwen2-7B)<br>• 33-Domain Term Hotword Biasing" }
        TURN@{ label: "<i class=\"fa fa-clock\" style=\"font-size:22px; color:#16A085\"></i> <b>Turn Detection Model</b><br>TEN (Qwen2.5-7B)<br>• Classifies: Finished / Unfinished / Wait" }
        TTS@{ label: "<i class=\"fa fa-bullhorn\" style=\"font-size:22px; color:#16A085\"></i> <b>TTS Synthesis Engine</b><br>GPT-SoVITS v4 (48kHz)<br>• Cloned Gu Yanwu Voice<br>• Bilingual: Chinese Ref (zh) / English Self-Bootstrap Ref (en)" }
  end
 subgraph RAG["<i class=fa style=font-size:18px;></i> RAG Retrieval Subsystem"]
    direction TB
        EMBED@{ label: "<i class=\"fa fa-code\" style=\"font-size:22px; color:#8E44AD\"></i> <b>Query Embedding</b><br>Qwen3-Embedding-8B (4096-dim)<br>• Also powers Semantic Router" }
        QDRANT@{ label: "<i class=\"fa fa-database\" style=\"font-size:24px; color:#8E44AD\"></i> <b>Vector Database</b><br>Qdrant (Collection: 'Guyanwu')<br>6,671 Chunks / 4096-dim" }
        RERANK@{ label: "<i class=\"fa fa-filter\" style=\"font-size:22px; color:#8E44AD\"></i> <b>Semantic Reranker</b><br>Qwen3-Reranker-8B" }
  end
 subgraph WEB["<i class=fa style=font-size:18px;></i> Live Web Search Subsystem"]
    direction TB
        WEBSEARCH@{ label: "<i class=\"fa fa-globe\" style=\"font-size:24px; color:#2C3E50\"></i> <b>Bocha (博查) Web Search API</b><br>• Present-Day Facts: Weather / News / Markets<br>• Freshness Auto-Tuned per Query<br>• Answers Post-1682 Questions the Persona Cannot" }
  end
 subgraph INFERENCE["<i class=fa style=font-size:18px;></i> LLM Inference Cluster"]
    direction TB
        LLM@{ label: "<i class=\"fa fa-brain\" style=\"font-size:24px; color:#C0392B\"></i> <b>Persona LLM (Guyanwu)</b><br>Qwen3.6-35B-A3B + LoRA SFT<br>• MoE (~3B Active Parameters/Token)<br>• 4,601 Curated Historical SFT Examples<br>• First-Person Historical Persona" }
        TOOL@{ label: "<i class=\"fa fa-wrench\" style=\"font-size:22px; color:#C0392B\"></i> <b>Tool Model</b><br>Qwen3.6 Base<br>• Context Summarization<br>• Elliptical Query Rewriting<br>• Route Classification<br>• Web-Result Relay in Persona Voice" }
  end
    EMBED --> QDRANT
    QDRANT --> RERANK
    MIC -- "1. Utterance Audio" --> GATEWAY
    GATEWAY -- "2. Audio & Subtitles Push" --> UE
    MIC -. "3. Barge-in Signal (~256ms)" .-> UE
    GATEWAY <-- "Speech-to-Text" --> STT
    GATEWAY <-- Turn State --> TURN
    GATEWAY <-- Audio Synthesis --> TTS
    GATEWAY -- Query --> EMBED
    RERANK -- Top Context Passages --> GATEWAY
    GATEWAY <-- "Search Query / Web Results" --> WEBSEARCH
    GATEWAY <-- Prompt + Context + Memory --> LLM
    GATEWAY <-. "Auxiliary Processing / Routing / Web Relay" .-> TOOL

    MIC@{ shape: rect}
    UE@{ shape: rect}
    GATEWAY@{ shape: rect}
    STT@{ shape: rect}
    TURN@{ shape: rect}
    TTS@{ shape: rect}
    EMBED@{ shape: rect}
    QDRANT@{ shape: cylinder}
    RERANK@{ shape: rect}
    WEBSEARCH@{ shape: rect}
    LLM@{ shape: rect}
    TOOL@{ shape: rect}
     MIC:::clientBox
     UE:::clientBox
     GATEWAY:::hubBox
     STT:::speechBox
     TURN:::speechBox
     TTS:::speechBox
     EMBED:::ragBox
     QDRANT:::ragBox
     RERANK:::ragBox
     WEBSEARCH:::webBox
     LLM:::llmBox
     TOOL:::llmBox
    classDef clientBox fill:#EBF5FB,stroke:#2980B9,stroke-width:1.5px,color:#1B2631
    classDef clientGroup fill:#F7FBFC,stroke:#3498DB,stroke-width:1.2px,stroke-dasharray: 4 2,color:#1B2631
    classDef hubBox fill:#FEF9E7,stroke:#D68910,stroke-width:2px,color:#1B2631
    classDef speechBox fill:#E8F8F5,stroke:#16A085,stroke-width:1.5px,color:#1B2631
    classDef speechGroup fill:#F2FDFB,stroke:#1ABC9C,stroke-width:1.2px,stroke-dasharray: 4 2,color:#1B2631
    classDef ragBox fill:#F4ECF7,stroke:#8E44AD,stroke-width:1.5px,color:#1B2631
    classDef ragGroup fill:#FAF5FF,stroke:#9B59B6,stroke-width:1.2px,stroke-dasharray: 4 2,color:#1B2631
    classDef webBox fill:#EBEEF2,stroke:#2C3E50,stroke-width:1.5px,color:#1B2631
    classDef webGroup fill:#F4F6F7,stroke:#34495E,stroke-width:1.2px,stroke-dasharray: 4 2,color:#1B2631
    classDef llmBox fill:#FDEDEC,stroke:#C0392B,stroke-width:1.5px,color:#1B2631
    classDef llmGroup fill:#FDF2E9,stroke:#E74C3C,stroke-width:1.2px,stroke-dasharray: 4 2,color:#1B2631
```
