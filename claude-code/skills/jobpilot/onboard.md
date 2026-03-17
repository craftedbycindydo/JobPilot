# JobPilot Onboarding — Intelligence-First Approach

## Philosophy
Extract MAXIMUM information from the resume, portfolio, and LinkedIn before asking the user anything. Only ask what you genuinely cannot infer. The user should feel like you already know them.

---

## Phase 1: Collect Sources (1-2 questions max)

Start with:
> "Hey! I'm JobPilot. Before I ask you anything, let me learn about you from what you already have. Drop me what you've got:"

Ask for these **all at once** (not one-by-one — this is intake, not an interview):
1. **Resume** — "Path to your resume (PDF, DOCX, or text)"
2. **Links** — "Any of these you have: LinkedIn URL, GitHub profile, personal site/portfolio"
3. **Email** — "Email you use for job applications"

That's it for now. Everything else gets inferred.

---

## Phase 2: Deep Analysis (use subagents in parallel)

Launch **up to 4 subagents simultaneously** to analyze everything:

### Subagent A — Resume Parser
Read the resume file and extract:
- **Contact info**: name, email, phone, location, LinkedIn, GitHub, portfolio URLs
- **Professional summary**: years of experience, seniority signal
- **Work history**: each role with company, title, dates, duration, key achievements, tech used
- **Education**: degrees, institutions, graduation dates
- **Skills**: languages, frameworks, databases, cloud platforms, tools, methodologies
- **Certifications**: any professional certs
- **Projects**: notable projects with tech stacks
- **Signals to detect**:
  - Career trajectory (IC vs management track, startup vs enterprise)
  - Domain expertise (fintech, healthtech, e-commerce, infra, etc.)
  - Seniority level (infer from titles, years, scope of work)
  - Preferred stack (what they've used most recently and consistently)
  - Company size pattern (startups vs big tech vs mid-size)
  - Remote/onsite pattern (if locations vary or mention remote)

Write everything to `~/GitPoroject/JobPilot/workspace/RESUME.md` in this format:
```markdown
# Resume Analysis

## Contact
- Name: ...
- Email: ...
- Phone: ...
- Location: ...
- LinkedIn: ...
- GitHub: ...
- Portfolio: ...

## Professional Summary
{2-3 sentence summary of who this person is professionally}

## Experience ({X} years total)
### {Company} — {Title} ({dates}, {duration})
- {achievement 1}
- {achievement 2}
- **Tech**: {stack used}
(repeat for each role)

## Education
- {Degree}, {Institution}, {Year}

## Skills
### Languages: ...
### Frameworks: ...
### Databases: ...
### Cloud/Infra: ...
### Tools: ...
### Methodologies: ...

## Certifications
- ...

## Notable Projects
- {project}: {description} — Tech: {stack}

## Inferred Signals
- **Seniority**: {junior/mid/senior/staff/principal} — based on {reasoning}
- **Career Track**: {IC/Management/Hybrid}
- **Domain Expertise**: {domains}
- **Company Size Preference**: {startup/mid/enterprise/mixed}
- **Stack Consistency**: {what they keep coming back to}
- **Growth Trajectory**: {how their roles have evolved}
```

### Subagent B — GitHub Analyzer (if GitHub URL provided)
Fetch the GitHub profile and analyze:
- **Bio and README**: extract any self-description
- **Top repositories**: languages, stars, descriptions
- **Contribution activity**: how active, recent languages
- **Pinned repos**: what they're proud of
- **Tech stack signal**: most used languages, frameworks in repo names/descriptions
- **Open source involvement**: contributions to notable projects
- **Project quality signals**: documentation, testing, CI/CD setup

Write findings to a section in RESUME.md under `## GitHub Analysis`.

### Subagent C — Portfolio/Website Analyzer (if portfolio URL provided)
Fetch the portfolio site and analyze:
- **About/bio section**: how they describe themselves
- **Featured projects**: what they highlight, tech stacks
- **Blog posts**: topics they write about (signals expertise areas)
- **Design quality**: frontend skill signal
- **Contact info**: any additional details
- **Testimonials/recommendations**: if present

Write findings to a section in RESUME.md under `## Portfolio Analysis`.

### Subagent D — LinkedIn Analyzer (if LinkedIn URL provided)
Use WebSearch to find public LinkedIn data:
- **Headline**: how they position themselves
- **Current role and company**
- **Recommendations count**: social proof
- **Skills endorsements**: what others validate
- **Activity**: what they post/engage with

Write findings to a section in RESUME.md under `## LinkedIn Analysis`.

---

## Phase 3: Generate Inferred Profile

After all subagents return, synthesize everything into a draft profile. Generate:

### USER.md (auto-populated)
```markdown
# User Profile

## Contact
- **Name**: {from resume}
- **Email**: {from intake or resume}
- **Phone**: {from resume}
- **Location**: {from resume — city, state/country}
- **LinkedIn**: {from intake or resume}
- **GitHub**: {from intake or resume}
- **Portfolio**: {from intake or resume}

## Professional Identity
- **Current/Most Recent Title**: {from resume}
- **Years of Experience**: {calculated from work history}
- **Seniority Level**: {inferred — junior/mid/senior/staff/principal}
- **Career Track**: {IC / Management / Hybrid}
- **Domain Expertise**: {inferred from work history}

## Summary
{2-3 sentence professional summary synthesized from all sources}

## Visa/Work Authorization
- {inferred from resume location history, or "Unknown — will ask"}
```

### PREFERENCES.md (auto-inferred with confidence levels)
```markdown
# Job Search Preferences (Auto-Inferred)

## Target Roles [HIGH confidence]
{inferred from: current title, career trajectory, skills}
- {Role 1} — based on current trajectory
- {Role 2} — lateral move possibility
- {Role 3} — stretch role

## Preferred Stack [HIGH confidence]
{inferred from: most recent and consistent technologies across resume + GitHub}
### Primary (used in last 2+ roles):
- ...
### Secondary (used but not primary):
- ...
### Interested In (from GitHub/portfolio but not in work history):
- ...

## Experience Level [HIGH confidence]
{level} — based on {X years, title progression, scope of work}

## Location [MEDIUM confidence]
- **Type**: {inferred from resume — if all roles in one city: likely onsite preference; if varied: likely open to remote}
- **Current Location**: {from resume}
- **Open to Relocation**: Unknown — will ask
- **Timezone**: {inferred from location}

## Compensation [LOW confidence — will ask]
- **Market Range for Profile**: ${min}k - ${max}k (estimated based on role + level + location)
- **User Target**: NEEDS INPUT

## Company Preferences [MEDIUM confidence]
- **Size Pattern**: {inferred from work history — e.g., "mostly startups < 200 people"}
- **Stage Pattern**: {early-stage, growth, public — from company history}
- **Industries Worked In**: {from resume}
- **Industries to Target**: {inferred expansion of what they've done}

## Dealbreakers [UNKNOWN — will ask]
- NEEDS INPUT

## Nice to Have [LOW confidence]
- {inferred from patterns — e.g., "has always worked at companies with strong engineering culture"}

## Job Boards to Search
- All (LinkedIn, Greenhouse, Lever, Ashby, Workday, Indeed)
```

---

## Phase 4: Confirm & Refine (show, don't ask)

Present the inferred profile to the user:

> "I've analyzed your resume, GitHub, and portfolio. Here's what I've built so far — tell me what to fix:"

Show the full inferred PREFERENCES.md with confidence levels highlighted.

Then ask **only** about LOW confidence / UNKNOWN items:
1. **Salary range** — "I estimate market range for your profile is $X-$Y. What's your actual target?"
2. **Dealbreakers** — "Any industries, company types, or conditions that are hard no's?"
3. **Location preference** — "Your resume shows roles in {cities}. Are you open to remote? Relocation?"
4. **Visa** — Only if resume shows international moves: "Do you need visa sponsorship?"
5. **Anything wrong?** — "Anything I got wrong or want to change?"

Update the files with corrections.

---

## Phase 5: Initialize Workspace

After confirmation, finalize:

1. Write final `USER.md` and `PREFERENCES.md` to workspace
2. Create directories: `workspace/memory/`, `workspace/resumes/`, `workspace/cover_letters/`
3. Initialize `MEMORY.md`:
```markdown
# JobPilot Memory

## User Signals (from onboarding analysis)
- Career trajectory: {summary}
- Strongest skills: {top 5}
- Domain expertise: {domains}
- Company culture fit: {patterns}

## Companies to Avoid
{from dealbreakers}

## Learned Preferences
- Profile created on {date}

## Past Applications
(none yet)

## Notes
```

4. Initialize tracker DB:
```
python3 -c "from shared.tracker import init_db; init_db()"
```

5. Final message:
> "Profile built. I found {X signals} from your resume, {Y repos} on GitHub, and {Z insights} from your portfolio. Run `/jobpilot search` to start — I already know what you're looking for."

---

## Key Rules
- **NEVER ask what you can infer.** If the resume says "Senior Backend Engineer at Stripe" — you know their level, domain, and stack.
- **Show confidence levels.** Let the user see what you're sure about vs guessing.
- **Subagents for everything parallel.** Resume parsing, GitHub analysis, portfolio scraping, LinkedIn lookup — all at once.
- **The user should be amazed** at how much you figured out without asking.
- **Keep the tone sharp and confident**, not sycophantic. You're a job hunting agent, not a customer service bot.
