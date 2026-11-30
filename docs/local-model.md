# Running Leash with a local model

I wanted Leash to work with no API key and no internet, so there is a provider called local. It talks to any server that speaks the OpenAI chat API, which includes Ollama, LM Studio and vLLM. "ollama" works as another name for it.

The model still never acts. It reads the mail and picks handles like @sender, and the same firewall, policy and executor stand between it and anything that happens. A local model changes who writes the plan, not what the plan is allowed to do.

## Settings

LEASH_PROVIDER=local (or ollama, or --provider local on the command line). The "auto" setting never picks it, so nothing changes for anyone who does not ask for it.

LEASH_LOCAL_BASE_URL is the address of the server. The default is http://localhost:11434/v1, which is where Ollama listens.

LEASH_LOCAL_MODEL is the model name. The default is qwen2.5:7b. I picked it because it is small enough for a normal laptop and follows JSON instructions reasonably well. Use whatever you have pulled.

LEASH_LOCAL_API_KEY is optional. Local servers ignore the key, so Leash sends a placeholder unless you set one.

The same defaults live in config/agent.toml under [llm.local], if you prefer a file to environment variables.

## Ollama

1. Install Ollama and start it.
2. Pull a model: ollama pull qwen2.5:7b
3. Start Leash with LEASH_PROVIDER=local python -m leash up, then in another terminal send mail and run python -m leash run (with the same LEASH_PROVIDER).

On Windows PowerShell, set $env:LEASH_PROVIDER = "local" first, then run the commands.

## LM Studio

1. Load a model and start the local server from the Developer tab. It listens on http://localhost:1234/v1.
2. Set LEASH_LOCAL_BASE_URL=http://localhost:1234/v1 and LEASH_LOCAL_MODEL to the model name LM Studio shows.
3. Run with LEASH_PROVIDER=local.

## What is different from Groq

Cost shows $0, and the free-tier pacing that Groq needs is switched off, because a local server has no token limit.

Groq gets a strict JSON schema in the request. Local servers do not all accept that, so for the local provider Leash asks for plain JSON (response_format json_object), and it puts the schema in the prompt instead. If your server rejects even that, set response_format = "none" under [llm.local] in config/agent.toml.

Either way Leash checks every answer against the schema itself. If the answer is not valid, it asks once more with the errors, and after that it gives up on that message. The message then goes to the owner's NeedsYou folder and nothing is sent. This is the same fail-closed behaviour as with Groq.

## What I did and did not test

I tested this against a fake OpenAI-compatible server that I run inside the tests (tests/test_local_model.py). It answers with the same rules as the offline mock model. So the provider choice, the URL and model settings, the request format and the fail-closed behaviour are tested. I did not run a real Ollama or LM Studio model, and I did not download one.

Smaller models make more mistakes with JSON and with dates. Because the code rejects bad output instead of guessing, a weak model will not do anything dangerous, but it will send more mail to NeedsYou for the owner to read. If you see a lot of that, try a larger model before blaming Leash.
