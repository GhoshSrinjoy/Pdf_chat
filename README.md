balancing clarity with personality.

*“I asked my AI to summarize a 200-page PDF. It replied, ‘How much time do you have?’”*  

# 📚 Llama3 PDF Chat  

A lightweight assistant that lets you **chat with your PDFs**  powered by **Llama3** via **LangChain’s experimental tools**.  

Just drop your PDFs in a folder, ask a question, and get detailed, structured answers with citations from the text.  

🔗 **Repo:** https://github.com/GhoshSrinjoy/Llama3_pdf_chat  

---

## Executive Summary  

This project connects **local document retrieval** with the **Llama3 model** from **Ollama**, creating an offline-capable RAG-style chatbot.  

Here’s what it does:  
1. Reads and parses all PDFs in a given folder  
2. Embeds and stores the text for retrieval  
3. Runs your query through Llama3 for context-aware answers  
4. Returns structured responses grounded in the actual documents  

It’s perfect for research, technical documentation, or just exploring your own data  no APIs, no OpenAI key, no upload needed.  

---

## Methodology  

### 🧠 Pipeline Overview  
1. **PDF Parsing**  Extracts text chunks from all files in the chosen directory  
2. **Embedding & Retrieval**  Builds semantic indexes using LangChain tools  
3. **Model Querying**  Uses **Llama3 (via Ollama)** to interpret questions and synthesize answers  
4. **Structured Response Generation**  Returns clean, readable output with relevant snippets  

Everything happens **locally**. No cloud dependencies, no token limits beyond your own hardware.
## Prerequisites

- Python 3.10+
- Pip package manager
- [Ollama](https://ollama.com) installed on your system
- Llama3 model, which can be downloaded by running `ollama run llama3` after installing Ollama
- PDFs kept in a single folder.

## Installation

### 1. Install Dependencies

First, ensure you have the required Python dependencies. You can install them using the provided `requirements.txt` file.

```sh
pip install -r requirements.txt
```

### 2. Install Ollama and Llama3

Make sure Ollama is installed on your system. Follow the installation instructions on the [Ollama website](https://ollama.com).

After installing Ollama, download the Llama3 model by running:

```sh
ollama run llama3
```

## Usage

### Running the Script

Save the script as `bot.py` and run it from the command line:

```sh
python bot.py
```

### Interacting with the Assistant

- The assistant will prompt you to enter your query.
- You can enter your query interactively, and the assistant will process the PDFs and display the top results with structured answers.
- Type 'exit' to quit the script.

### Example Queries

- `Enter your query (or type 'exit' to quit): How to dynamically add, change, and/or remove properties (keys) from dictionary objects?`

## License

This project is licensed under the Apache License.

## Contributing

Contributions are welcome! Please open an issue or submit a pull request for any improvements or bug fixes.
