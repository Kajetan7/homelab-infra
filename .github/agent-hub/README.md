# agent-hub (zarządzane z Kajetan7/agent-hub)

Pliki w tym katalogu oraz pliki wymienione w `manifest.json` są synchronizowane z
[Kajetan7/agent-hub](https://github.com/Kajetan7/agent-hub). Nie edytuj ich tutaj, bo następna
synchronizacja je nadpisze. Zmiany wprowadzaj w hubie.

## Ściągawka

| Chcę… | Zrób to w issue |
|---|---|
| Rozpisać zadanie technicznie | label `agent:plan` albo komentarz `/plan` |
| Poprawić plan | komentarz `/replan <co zmienić>` |
| Zatwierdzić plan i odpalić wykonawców | label `plan:approved` albo komentarz `/approve` |
| Zlecić od razu, bez planu | label `exec:app` / `exec:infra` / `exec:platform` / `exec:content` |
| Wymusić kolejne review PR | komentarz `/review` w PR (startuje też samo po zakończeniu sesji Copilota) |
| Poprosić wykonawcę o zmianę | komentarz `@copilot <prośba>` w PR |
| Zatrzymać automatykę | label `agent:stop` |

Statusy (`status:*` oraz pole Status w GitHub Project): Backlog → Planning → Plan review →
Ready → In progress → To check → In review → Done. Gdy automatyka się wysypie: Blocked.

Komendy przyjmowane są tylko od właściciela (`trusted_actors` w `config.json`).
