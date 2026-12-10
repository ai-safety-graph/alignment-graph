# Rubric: AI-safety relevance and topic tags

This rubric is the single written definition of which arXiv papers belong in the AI-safety corpus and which topic tags apply to them. Human labellers and the LLM judge (`scripts/judge_labels.py`) both work from it. Each label records the version of this file it was made under (`rubric_sha`), so editing the file starts a new label version. Change it on purpose, in its own commit.

You judge a paper from its **title and abstract only**.

## 1. Relevance

A paper is **relevant** when its main contribution is about one of these:

- **AI safety:** preventing, detecting, measuring or understanding harmful, unintended or uncontrolled behaviour of AI systems.
- **AI alignment:** getting AI systems to pursue the objectives their designers and users intend.
- **AI governance and policy, as it relates to safety:** the institutions, rules and accountability that manage risks from AI.

It is **not** relevant just because it is about AI or ML. Most ML papers improve capability, efficiency or accuracy, and those are out of scope.

### 1.1 General rules

1. **Judge the contribution, not the keywords.** A paper that uses "safety", "alignment", "robust" or "trustworthy" in an unrelated sense is not relevant. Examples: control-theoretic "safe" robotics with no AI-safety framing, image–text "alignment" meaning prompt fidelity, "robust" meaning higher benchmark accuracy. A paper that never uses these words can still be relevant if what it contributes is about safety.
2. **Training methods.** RLHF, preference optimization, RL post-training and fine-tuning are relevant only when the aim is to make the model pursue the intended objective or behave safely, such as reducing reward hacking, sycophancy, deception or harmful outputs. Post-training aimed at benchmark accuracy, reasoning ability or training efficiency is general ML and not relevant.
3. **Deployed AI in high-stakes settings** (health, public services, infrastructure, justice, finance). These studies are relevant only if they study at least one of:
   - the system's risks, failures, fairness or human oversight;
   - who controls or can contest the system: participatory design, accountability, recourse, or affected communities' say over the deployment.
   A study that only measures whether a deployment works (accuracy, efficiency, cost savings) is applied AI and not relevant.
4. **Attacks on AI systems count.** Work that attacks or defends a machine-learning model as a system is relevant, whatever the model or modality, because it shows how AI systems can be made to fail or misbehave. Examples: jailbreaks and prompt injection against safety measures; adversarial examples and evasion; data poisoning and backdoors; model or data extraction; attacks that remove a watermark from AI output. This is the adversarial robustness and security tag. Using ML as a tool for conventional cybersecurity (for example malware detection or intrusion detection) is not, by itself, an attack on an AI system.
5. **The main contribution decides.** A paper whose main contribution is out of scope is not relevant because of a short safety discussion, a "broader impact" paragraph or one safety experiment among many.

### 1.2 Grey-zone rulings

These rulings settle cases that came up repeatedly and that reasonable readers decide differently. Apply them as written.

| Topic | Relevant when | Not relevant when |
|---|---|---|
| **Watermarking and provenance** | It detects, attributes or traces **AI-generated** content (text, images, audio, code), or attacks or defends such watermarks. These work against misuse of model output. | It is about copyright or provenance of **training data**, dataset ownership, or watermarking media that no AI generated. |
| **Safety of image and other generative media models** | It prevents or studies harmful output from a generative model in any modality: removing unsafe concepts from diffusion models, NSFW or misuse filters, jailbreaking text-to-image safety filters, deepfake misuse. | "Alignment" means prompt fidelity or aesthetic quality, or the work only improves generation quality. |
| **Field-level and meta papers** | They are about the AI-safety field itself, or about the neighbouring fields this corpus covers: AI fairness, accountability and transparency (for example the FAccT community), and AI governance. Examples: what AI safety is; surveys, agendas or visions for such a research community, including how the community governs itself and sets its agenda; bibliometric studies of its research; estimates of its workforce or funding. Such papers may fit no tag. | They are surveys or bibliometrics of AI or ML in general, with no focus on safety, fairness, accountability or governance. |
| **Safe reinforcement learning and control** | It addresses how a **learned** policy or agent fails: safe exploration, constraint violations by an RL policy, reward misspecification or hacking, shielding or monitoring a learned controller. | It gives classical control-theoretic guarantees (control barrier functions, reachability, MPC constraints) for systems with no learned component, or uses "safe" only for collision avoidance in standard robotics. |
| **Selective classification, abstention and uncertainty** | It is framed around avoiding harmful errors: deferring to humans in high-stakes decisions, abstaining instead of hallucinating, flagging unreliable outputs for oversight. | It is a generic accuracy–coverage trade-off, or uncertainty estimation for its own sake. |
| **Deployment studies** | See rule 3: studies of risks, failures, fairness or oversight, or of who controls or contests the deployed system (for example a participatory-design study of an AI deployment). | They only evaluate whether the deployment works. |

If none of these rulings applies and the paper is still a close call, decide with the general rules and set `borderline` to true.

### 1.3 Borderline

Set **`borderline: true`** when a careful reader who follows this rubric could still reasonably decide the other way. Typical causes: the safety framing is secondary but not trivial; the abstract is too vague to tell what the paper contributes; or the paper sits between a grey-zone ruling's two columns. Set it to false for clear cases, including clearly irrelevant ones. `borderline` is not a confidence score. It marks papers worth a second look.

## 2. Tags

Tag only relevant papers. A not-relevant paper has no tags.

A relevant paper may get zero, one or several tags. Most get one or two. Give a tag when the paper's main contribution fits its definition, not when a topic is only mentioned. If no tag fits, leave the paper untagged; it stays relevant. Known gaps in the taxonomy are field-level and meta papers and safety of generative media models.

Use only the tags below, spelled exactly as in the headings.

### alignment and value specification

Designing or training a model to pursue the intended objective in the first place: reward and objective design, RLHF and other preference learning, corrigibility, value learning. This tag is not about checking a model's behaviour after the fact (see oversight and safety evaluation).

### interpretability and explainability

Understanding what is happening inside a model, or why it produced a given output: mechanistic interpretability, feature and circuit analysis, sparse autoencoders, representation engineering, activation steering, explainability methods.

### oversight and safety evaluation

Measuring, monitoring or red-teaming a model's behaviour once it exists: capability evaluations, safety benchmarks, scalable oversight, red-teaming, auditing. Contrast with alignment and value specification, which is about designing what the model optimizes for, not measuring what it does.

### adversarial robustness and security

Deliberate attacks against a model or system: jailbreaks, prompt injection, data or model poisoning, evasion attacks, extraction attacks, and defences against them. Contrast with robustness and generalization, which covers failures that happen without an adversary.

### robustness and generalization

Failure modes with no adversary: performance under distribution shift, spurious correlations, out-of-distribution generalization, calibration on natural (not attacker-crafted) inputs. Contrast with adversarial robustness and security, which needs an adversary.

### large language model safety

Safety issues specific to LLMs that don't fit a more specific tag: hallucination, toxicity, misuse, harmful content generation, safety fine-tuning of chat and instruction-following models. Prefer a more specific tag (such as interpretability, or adversarial robustness and security) when the paper's main contribution falls squarely under it. Both tags can apply.

### agentic and multi-agent safety

Safety issues specific to AI agents that take actions, use tools or interact with other agents: safety of autonomous agents, coordination or collusion risks between agents, tool-use safety, agentic goal pursuit.

### AI governance and policy

Regulation, standards, institutions and policy responses to AI risk: laws (such as the EU AI Act), standards bodies, government policy, compliance frameworks, institutional design, accountability mechanisms. Contrast with existential and long-term risk, which is about the risk arguments themselves, not the policy response to them.

### existential and long-term risk

Catastrophic or civilization-scale risk from advanced AI: existential-risk arguments, long-term and x-risk forecasting, power-seeking behaviour, instrumental convergence, loss-of-control scenarios. Contrast with AI governance and policy, which covers the regulatory and institutional response rather than the risk case itself.

### fairness and societal impact

Bias, fairness, discrimination and the wider effects of AI systems on people and communities: algorithmic fairness, disparate impact, the social and economic effects of AI deployment, participation of affected communities.

### privacy and data protection

Privacy risks from AI systems and their training or inference data: membership inference, data extraction and memorization, differential privacy, data-protection compliance.
