```mermaid
---
title: "Figure 1. Cascaded architecture and per-turn data flow of the Gu Yanwu spoken dialogue system"
---
%%{init: {"theme":"neutral","themeVariables":{"fontFamily":"Georgia, 'Times New Roman', serif","fontSize":"14px","lineColor":"#333","clusterBkg":"#ffffff","clusterBorder":"#666"},"flowchart":{"nodeSpacing":40,"rankSpacing":65,"curve":"linear"}}}%%
flowchart LR
    SPK(["<b>Speaker</b><br/>(human user)"]):::actor

    subgraph FE["&#9312; Speech Interaction Frontend"]
        direction TB
        MIC["Microphone Client<br/><i>Silero VAD v5; acoustic barge-in</i>"]
        REN["3D Rendering Client<br/><i>Unreal Engine + Audio2Face-3D</i>"]
    end

    subgraph SU["&#9313; Speech Understanding"]
        direction TB
        ASR["Automatic Speech Recognition<br/><i>FireRedASR2-LLM (Qwen2-7B)</i>"]
        TURN["Turn-Taking Detection<br/><i>TEN (Qwen2.5-7B)</i>"]
    end

    subgraph DM["&#9314; Dialogue Management &amp; Orchestration"]
        GW["<b>Central Gateway</b> (FastAPI)<br/><i>language identification (zh / en)</i><br/><i>three-tier query routing</i><br/><i>session memory + summarization</i><br/><i>language-matched output filtering</i>"]
    end

    subgraph KR["&#9315; Knowledge &amp; Reasoning"]
        direction TB
        EMB["Query Encoder<br/><i>Qwen3-Embedding-8B (4096-d)</i>"] --> VDB[("Vector Store<br/><i>Qdrant · 6,671 × 4096-d</i>")] --> RRK["Neural Reranker<br/><i>Qwen3-Reranker-8B</i>"]
        LLM["Persona LLM<br/><i>Qwen3.6-35B-A3B (MoE) + LoRA</i>"]
        TOOL["Auxiliary LLM<br/><i>Qwen3.6 (base)</i>"]
        WEB["Web Search Service<br/><i>Bocha API (external)</i>"]
    end

    subgraph SG["&#9316; Speech Generation"]
        TTS["Speech Synthesis<br/><i>GPT-SoVITS v4; bilingual prompts</i><br/><i>zero-shot cloning · 16-bit / 48 kHz</i>"]
    end

    SPK    -- "speech" --> MIC
    MIC    -- "utterance audio (WAV)" --> ASR
    ASR    -- "transcript" --> TURN
    TURN   -- "text + turn state" --> GW
    GW     -- "dense query" --> EMB
    RRK    -- "reranked evidence" --> GW
    GW     -- "prompt + context + memory" --> LLM
    LLM    -- "generated response" --> GW
    GW     -. "routing / rewriting / relay" .-> TOOL
    GW     -. "real-time facts" .-> WEB
    GW     -- "response text (language-matched)" --> TTS
    TTS    -- "synthesized waveform" --> REN
    REN    -- "audio + visemes" --> SPK

    classDef actor  fill:#ffffff,stroke:#000,stroke-width:1.5px,color:#000
    classDef mod    fill:#fafafa,stroke:#333,stroke-width:1px,color:#111
    class MIC,REN,ASR,TURN,GW,EMB,VDB,RRK,LLM,TOOL,WEB,TTS mod

    linkStyle default stroke:#333,stroke-width:1px
```
