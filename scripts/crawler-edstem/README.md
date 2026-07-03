# EdStem Discussion Crawler

This folder contains a small crawler for EdStem course discussions.

It uses the official Ed API with your API token and exports:

- Thread-level discussion metadata
- Thread content
- Category and subcategory
- Vote/view/reply counts
- Status flags such as answered, pinned, locked, private, archived
- Best-effort thread details, including replies/comments and user stubs

## Folder Layout

```text
~/test
└── scripts/
    └── crawler-edstem/
        ├── README.md
        └── fetch_edstem_discussions.py.py
```

## What The Script Does

The script performs two phases:

1. Fetch the course thread list from the Ed API.
2. Best-effort expand each thread to include replies/comments.

If thread detail expansion fails for one post, the script keeps the thread-list
record instead of aborting the entire export.

## What It Crawls

For each discussion thread, the export can include:

- `id`
- `number`
- `course_id`
- `type`
- `title`
- `content`
- `document`
- `category`
- `subcategory`
- `subsubcategory`
- `reply_count`
- `view_count`
- `unique_view_count`
- `star_count`
- `flag_count`
- `vote_count`
- `unresolved_count`
- `accepted_id`
- `is_answered`
- `is_staff_answered`
- `is_student_answered`
- `is_pinned`
- `is_locked`
- `is_private`
- `is_archived`
- `is_anonymous`
- `anonymous_comments`
- `approved_status`
- `created_at`
- `updated_at`
- `deleted_at`
- `pinned_at`
- `glanced_at`
- `anonymous_id`
- `vote`
- `user_id`
- `user`

When reply expansion succeeds, the export also adds:

- `thread_detail_url`
- `detail`
- `users`
- `comments`
- `answers`

## Requirements

- Python 3.11+ recommended
- An EdStem API token

The script does not require third-party Python packages.

## Token Configuration

Never paste the token into chat or commit it to git.

The script reads the token in this order:

1. `--token`
2. `EDSTEM_TOKEN`
3. `AI_TOKEN`
4. `~/.config/edstem/token`
5. `./.edstem_token`

### Recommended local file

```bash
mkdir -p ~/.config/edstem
printf '%s' 'YOUR_TOKEN_HERE' > ~/.config/edstem/token
chmod 600 ~/.config/edstem/token
```

You can also store it in the project directory:

```bash
printf '%s' 'YOUR_TOKEN_HERE' > .edstem_token
chmod 600 .edstem_token
```

## API Base

The script uses the documented Ed API base:

```text
https://edstem.org/api
```

For regional course URLs such as `https://edstem.org/au/...`, the script
preserves the region prefix when needed.

## Usage

Run from the folder containing the script:

```bash
python3 fetch_edstem_discussions.py.py \
  "https://edstem.org/au/courses/24536/discussion"
```

Or with an explicit token file:

```bash
python3 fetch_edstem_discussions.py.py \
  "https://edstem.org/au/courses/24536/discussion" \
  --token-file ~/.config/edstem/token
```

## Common Options

Fetch only the first 50 threads:

```bash
python3 fetch_edstem_discussions.py.py \
  "https://edstem.org/au/courses/24536/discussion" \
  --limit 50
```

Use a smaller page size:

```bash
python3 fetch_edstem_discussions.py.py \
  "https://edstem.org/au/courses/24536/discussion" \
  --page-size 50
```

Disable reply expansion:

```bash
python3 fetch_edstem_discussions.py.py \
  "https://edstem.org/au/courses/24536/discussion" \
  --no-expand-replies
```

Write CSV instead of JSON:

```bash
python3 fetch_edstem_discussions.py.py \
  "https://edstem.org/au/courses/24536/discussion" \
  --format csv > edstem_discussions.csv
```

## Output

By default the script prints JSON to stdout, so redirect it to a file:

```bash
python3 fetch_edstem_discussions.py.py \
  "https://edstem.org/au/courses/24536/discussion" \
  > edstem_discussions.json
```

Each exported thread is a dictionary. If reply expansion succeeds, the
dictionary includes:

- `detail`: the full thread object from the thread detail endpoint
- `users`: user records returned by the thread detail endpoint
- `comments`: flattened comment/reply tree
- `answers`: flattened answer tree

## Notes And Limitations

- This crawler uses the official API and only fetches data you can access with
  your token.
- The thread list is paginated, so the script fetches multiple pages until it
  reaches the end or the `--limit` value.
- Reply expansion is best-effort. If a particular thread detail endpoint fails,
  the script keeps the base thread record.
- The exported `comments` and `answers` are normalized into a flatter shape and
  include `parent_id` and `depth` fields when nested replies are present.
- The script is intended for analysis and export, not for high-volume syncing.

## Example Workflow

```bash
mkdir -p ~/.config/edstem
printf '%s' 'YOUR_TOKEN_HERE' > ~/.config/edstem/token
chmod 600 ~/.config/edstem/token

python3 fetch_edstem_discussions.py.py \
  "https://edstem.org/au/courses/24536/discussion" \
  > edstem_discussions.json
```

## Security

Treat the token like a password:

- do not post it in chat
- do not commit it to git
- do not share the token file

