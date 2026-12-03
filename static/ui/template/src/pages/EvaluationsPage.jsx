import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Alert, Box, Button, Checkbox, CircularProgress, FormControlLabel, Link, MenuItem, Paper, Table, TableBody, TableCell, TableContainer,
  TableHead, TableRow, TextField, Typography,
} from '@mui/material'
import PageHeader from '../components/PageHeader.jsx'
import { ACCESS_DENIED_MESSAGE, apiGet, apiPost, uploadToPlatform } from '../lib/api.js'
import { formatDate } from '../lib/format.js'
import { isSyncStillRunning } from '../lib/syncState.js'
import {
  COLUMN_ROLES, DEFAULT_SAMPLE_SIZE, MAX_HEADER_ROW, POLL_MS, compareProblem, compareRows, emptyMappingForm, evaluationAppeared,
  gapCounts, gradeRows, keepWaiting, mappingFromForm, mappingProblems, newestId, previewColumns, questionRows, sampleSizeProblem, scoreRows,
  unscoredRows, worstRows,
} from '../lib/evaluations.js'

const DESCRIPTION = 'Load a gold set of reviewed answers, score a run against it and compare two evaluations of the same gold set.'
const LIST_LIMIT = 'limit=200'

const loadError = (error, text) => (error.isAccessDenied ? ACCESS_DENIED_MESSAGE : error.status === 404 ? 'This evaluation does not exist.' : text)

function Loading({ text }) {
  return (
    <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
      <CircularProgress size={16} aria-hidden /> {text}
    </Box>
  )
}

const ValueTable = ({ caption, head, rows }) => (
  <TableContainer>
    <Table size="small">
      <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>{caption}</caption>
      <TableHead>
        <TableRow>{head.map(h => <TableCell key={h} component="th" scope="col">{h}</TableCell>)}</TableRow>
      </TableHead>
      <TableBody>
        {rows.map(cells => (
          <TableRow key={cells[0]}>{cells.map((cell, index) => <TableCell key={index}>{cell}</TableCell>)}</TableRow>
        ))}
      </TableBody>
    </Table>
  </TableContainer>
)

// ---------------------------------------------------------------- load a gold set

function PreviewTable({ sheet }) {
  const columns = previewColumns(sheet)
  return (
    <Box sx={{ mb: 2 }}>
      <Typography variant="subtitle2">{sheet.name}</Typography>
      {columns.length === 0 ? <Typography color="text.secondary">No cells in the first rows.</Typography> : (
        <ValueTable
          caption={`First rows of ${sheet.name}`} head={['Row', ...columns]}
          rows={sheet.rows.map(row => [String(row.row), ...columns.map(letter => row.cells[letter] ?? '')])}
        />
      )}
    </Box>
  )
}

// The gold file goes from the browser to the platform artifacts API, then the page names it to the plugin.
// The plugin deletes it after the load; a preview keeps it.
function LoadCard({ onLoaded }) {
  const [form, setForm] = useState(emptyMappingForm)
  const [file, setFile] = useState(null)
  const [preview, setPreview] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const set = patch => setForm(prev => ({ ...prev, ...patch }))
  const problems = mappingProblems(form)

  const upload = async () => {
    const target = await apiPost('/gold-sets/uploads', {})
    await uploadToPlatform(target.path, file, target.prefix + file.name)
  }

  const run = async action => {
    setBusy(true)
    setError(null)
    try {
      await action()
    } catch (failure) {
      setError(failure.message)
    } finally {
      setBusy(false)
    }
  }

  const showPreview = () => run(async () => {
    await upload()
    setPreview(await apiPost('/gold-sets/preview', { file: file.name }))
  })

  const create = () => run(async () => {
    // The file may be gone after an earlier load, so it is uploaded again for each create.
    await upload()
    const body = { name: form.name.trim(), file: file.name, mapping: mappingFromForm(form) }
    if (form.description.trim()) body.description = form.description.trim()
    const gold = await apiPost('/gold-sets', body)
    setFile(null)
    setPreview(null)
    setForm(emptyMappingForm())
    onLoaded(gold)
  })

  return (
    <Paper variant="outlined" component="section" aria-labelledby="gold-load-h" sx={{ p: 3, mb: 3 }}>
      <Typography id="gold-load-h" component="h2" variant="h2" sx={{ mb: 2 }}>Load a gold set</Typography>
      {error && <Alert severity="error" variant="outlined" onClose={() => setError(null)} sx={{ mb: 2 }}>{error}</Alert>}
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: '1fr', md: '1fr 1fr' } }}>
        <TextField label="Name" value={form.name} onChange={event => set({ name: event.target.value })} size="small" required />
        <TextField label="Description" value={form.description} onChange={event => set({ description: event.target.value })} size="small" />
        <Box>
          <Button variant="outlined" component="label" disabled={busy}>
            {file ? file.name : 'Choose an .xlsx file'}
            <input
              type="file" hidden accept=".xlsx"
              onChange={event => { setFile(event.target.files?.[0] ?? null); setPreview(null) }}
            />
          </Button>
        </Box>
        <Box>
          <Button variant="outlined" onClick={showPreview} disabled={busy || !file}>Show the first rows</Button>
        </Box>
      </Box>
      {preview && (
        <Box sx={{ mt: 2 }}>
          {preview.sheets.map(sheet => <PreviewTable key={sheet.name} sheet={sheet} />)}
        </Box>
      )}
      <Typography variant="subtitle2" sx={{ mt: 3, mb: 1 }}>Columns (a letter from A to XFD)</Typography>
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: '1fr 1fr', md: 'repeat(6, 1fr)' } }}>
        {COLUMN_ROLES.map(({ key, label, required }) => (
          <TextField
            key={key} label={label} value={form[key]} size="small" required={required}
            onChange={event => set({ [key]: event.target.value })}
          />
        ))}
      </Box>
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: '1fr', md: 'repeat(3, 1fr)' }, mt: 2 }}>
        <TextField
          select label="Sheets" value={form.sheetMode} onChange={event => set({ sheetMode: event.target.value })} size="small"
          helperText={form.sheetMode === 'all_but_first' ? 'The first sheet holds the instructions' : undefined}
        >
          <MenuItem value="all">All sheets</MenuItem>
          <MenuItem value="all_but_first">All but the first sheet</MenuItem>
          <MenuItem value="pick">Pick sheets</MenuItem>
        </TextField>
        <TextField
          label="Header row" value={form.headerRow} onChange={event => set({ headerRow: event.target.value })} size="small"
          helperText={`1 to ${MAX_HEADER_ROW}; questions start on the next row`}
        />
        <TextField label="Separator of several documents in one cell" value={form.separator} onChange={event => set({ separator: event.target.value })} size="small" />
      </Box>
      {form.sheetMode === 'pick' && (
        <TextField
          sx={{ mt: 2 }} fullWidth size="small" label="Sheet names, one per line" multiline minRows={2}
          value={form.pickedSheets.join('\n')}
          onChange={event => set({ pickedSheets: event.target.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean) })}
        />
      )}
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: '1fr', md: '1fr 1fr' }, mt: 2 }}>
        <TextField
          label="Cell texts that mean the answer is intended not found" multiline minRows={2} size="small"
          value={form.notFoundText} onChange={event => set({ notFoundText: event.target.value })} helperText="One text per line"
        />
        <TextField
          label="Cell texts that mean a gap (not scored)" multiline minRows={2} size="small"
          value={form.gapText} onChange={event => set({ gapText: event.target.value })} helperText="One text per line"
        />
      </Box>
      {problems.length > 0 && (
        <Box component="ul" sx={{ color: 'text.secondary', mt: 2, mb: 0 }}>
          {problems.map(problem => <li key={problem}>{problem}</li>)}
        </Box>
      )}
      <Button sx={{ mt: 2 }} variant="contained" onClick={create} disabled={busy || !file || problems.length > 0}>
        {busy ? 'Working' : 'Load the gold set'}
      </Button>
    </Paper>
  )
}

// ---------------------------------------------------------------- start an evaluation

function StartCard({ goldSets, runs, onFinished }) {
  const [goldId, setGoldId] = useState('')
  const [runId, setRunId] = useState('')
  const [judge, setJudge] = useState(false)
  const [sample, setSample] = useState(String(DEFAULT_SAMPLE_SIZE))
  const [waiting, setWaiting] = useState(false)
  const [error, setError] = useState(null)
  const timer = useRef(null)
  const sampleProblem = sampleSizeProblem(sample)

  useEffect(() => () => clearTimeout(timer.current), [])

  const listFor = () => apiGet(`/evaluations?gold_set_id=${goldId}&run_id=${runId}`)

  // The gateway can cut a long request while the evaluation still runs. Ask the list every few seconds until an
  // evaluation of this gold set and run with a newer id appears, or give up after ten minutes. Start stays off meanwhile.
  const wait = (known, startedAt) => {
    timer.current = setTimeout(async () => {
      let items = []
      try {
        items = (await listFor()).items || []
      } catch (failure) {
        if (failure.isAccessDenied) { setWaiting(false); setError(failure.message); return }
      }
      const appeared = evaluationAppeared(items, Number(goldId), Number(runId), known)
      if (appeared) { setWaiting(false); onFinished(newestId(items, Number(goldId), Number(runId))); return }
      if (keepWaiting(Date.now() - startedAt)) { wait(known, startedAt); return }
      setWaiting(false)
      setError('The evaluation is taking longer than ten minutes. Look at the list later: it appears there when it ends.')
    }, POLL_MS)
  }

  const start = async () => {
    setError(null)
    setWaiting(true)
    let known = 0
    try {
      known = newestId((await listFor()).items || [], Number(goldId), Number(runId))
      const evaluation = await apiPost('/evaluations', {
        gold_set_id: Number(goldId), run_id: Number(runId), judge, sample_size: Number(sample),
      })
      setWaiting(false)
      onFinished(evaluation.id)
    } catch (failure) {
      if (isSyncStillRunning(failure)) { wait(known, Date.now()); return }
      setWaiting(false)
      setError(failure.message)
    }
  }

  return (
    <Paper variant="outlined" component="section" aria-labelledby="eval-start-h" sx={{ p: 3, mb: 3 }}>
      <Typography id="eval-start-h" component="h2" variant="h2" sx={{ mb: 2 }}>Evaluate a run</Typography>
      {error && <Alert severity="error" variant="outlined" onClose={() => setError(null)} sx={{ mb: 2 }}>{error}</Alert>}
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: '1fr', md: 'repeat(3, 1fr)' } }}>
        <TextField select label="Gold set" size="small" value={goldId} onChange={event => setGoldId(event.target.value)}>
          {goldSets.map(gold => <MenuItem key={gold.id} value={String(gold.id)}>{gold.name} ({gold.question_count} questions)</MenuItem>)}
        </TextField>
        <TextField select label="Run" size="small" value={runId} onChange={event => setRunId(event.target.value)}>
          {runs.map(run => <MenuItem key={run.id} value={String(run.id)}>{run.name} ({run.status})</MenuItem>)}
        </TextField>
        <TextField
          label="Answers to list for a person to check" size="small" value={sample} onChange={event => setSample(event.target.value)}
          error={Boolean(sampleProblem)} helperText={sampleProblem ?? 'Judged answers, drawn the same way for every evaluation of a gold set'}
        />
      </Box>
      <FormControlLabel
        sx={{ mt: 1 }} label="Grade the answers with the judge model"
        control={<Checkbox checked={judge} onChange={event => setJudge(event.target.checked)} />}
      />
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
        <Button variant="contained" onClick={start} disabled={waiting || !goldId || !runId || Boolean(sampleProblem)}>Start</Button>
        {waiting && <Loading text="Evaluating. This can take a few minutes." />}
      </Box>
    </Paper>
  )
}

// ---------------------------------------------------------------- list

function EvaluationList({ items, goldNames, selected, onSelect }) {
  const [a, b] = selected.map(id => items.find(item => item.id === id))
  const problem = selected.length === 2 ? compareProblem(a, b) : 'Tick two evaluations of one gold set to compare them.'
  return (
    <Paper variant="outlined" component="section" aria-labelledby="eval-list-h" sx={{ p: 3 }}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1 }}>
        <Typography id="eval-list-h" component="h2" variant="h2">Evaluations</Typography>
        <Button variant="outlined" component="a" disabled={Boolean(problem)} href={problem ? undefined : `#evaluations/compare?a=${a.id}&b=${b.id}`}>Compare</Button>
      </Box>
      {problem && selected.length === 2 && <Alert severity="info" variant="outlined" sx={{ mb: 1 }}>{problem}</Alert>}
      {items.length === 0 ? <Typography color="text.secondary">No evaluations yet.</Typography> : (
        <TableContainer>
          <Table size="small">
            <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>Evaluations</caption>
            <TableHead>
              <TableRow>
                <TableCell component="th" scope="col">Compare</TableCell>
                {['Evaluation', 'Gold set', 'Run', 'Coverage', 'Correct', 'Date'].map(h => <TableCell key={h} component="th" scope="col">{h}</TableCell>)}
              </TableRow>
            </TableHead>
            <TableBody>
              {items.map(item => {
                const rows = Object.fromEntries(scoreRows(item.scores).map(row => [row.label, row.value]))
                return (
                  <TableRow key={item.id} hover>
                    <TableCell padding="checkbox">
                      <Checkbox
                        checked={selected.includes(item.id)} onChange={() => onSelect(item.id)}
                        inputProps={{ 'aria-label': `Compare evaluation ${item.id}` }}
                      />
                    </TableCell>
                    <TableCell><Link href={`#evaluations/${item.id}`}>#{item.id}</Link></TableCell>
                    <TableCell>{goldNames[item.gold_set_id] ?? `Gold set ${item.gold_set_id}`}</TableCell>
                    <TableCell>#{item.run_id}</TableCell>
                    <TableCell>{rows.Coverage ?? 'n/a'}</TableCell>
                    <TableCell>{gradeRows(item.scores)?.[0].rate ?? 'No judge'}</TableCell>
                    <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatDate(item.created_at)}</TableCell>
                  </TableRow>
                )
              })}
            </TableBody>
          </Table>
        </TableContainer>
      )}
    </Paper>
  )
}

function EvaluationHome() {
  const [state, setState] = useState({ status: 'loading', goldSets: [], runs: [], items: [], error: null })
  const [selected, setSelected] = useState([])

  const load = useCallback(signal => Promise.all([
    apiGet('/gold-sets', { signal }), apiGet(`/runs?${LIST_LIMIT}&offset=0`, { signal }), apiGet('/evaluations', { signal }),
  ])
    .then(([gold, runs, evaluations]) => setState({
      status: 'ready', goldSets: gold.items || [], runs: runs.items || [], items: evaluations.items || [], error: null,
    }))
    .catch(error => {
      if (error.name === 'AbortError') return
      setState(prev => ({ ...prev, status: 'error', error: loadError(error, 'Could not load the evaluations. Try again in a moment.') }))
    }), [])

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load])

  // Two ticks at most: a third tick drops the oldest one.
  const toggle = id => setSelected(prev => (prev.includes(id) ? prev.filter(item => item !== id) : [...prev, id].slice(-2)))
  const goldNames = Object.fromEntries(state.goldSets.map(gold => [gold.id, gold.name]))

  return (
    <Box component="section" aria-labelledby="evals-h">
      <PageHeader id="evals-h" title="Evaluation" description={DESCRIPTION} />
      {state.status === 'loading' && <Loading text="Loading evaluations" />}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {state.status === 'ready' && (
        <>
          <LoadCard onLoaded={() => { setState(prev => ({ ...prev, status: 'loading' })); load() }} />
          <StartCard goldSets={state.goldSets} runs={state.runs} onFinished={id => { window.location.hash = `evaluations/${id}` }} />
          <EvaluationList items={state.items} goldNames={goldNames} selected={selected} onSelect={toggle} />
        </>
      )}
    </Box>
  )
}

// ---------------------------------------------------------------- one evaluation

function ScoreTables({ scores }) {
  const grades = gradeRows(scores)
  const counts = gapCounts(scores)
  const sample = scores?.sample || []
  const worst = worstRows(scores)
  const unscored = unscoredRows(scores)
  return (
    <>
      <ValueTable caption="Scores" head={['Metric', 'Value', 'Basis']} rows={scoreRows(scores).map(row => [row.label, row.value, row.note])} />
      <Typography sx={{ mt: 2 }} color="text.secondary">
        Gaps (no approved answer, not scored): {counts.gaps}, the app answered {counts.gapsAnswered}.
        Intended not found (the gold set expects no answer): {counts.intendedNotFound}.
      </Typography>
      {grades ? (
        <Box sx={{ mt: 2 }}>
          <Typography variant="subtitle2">Judge grades</Typography>
          <ValueTable caption="Judge grades" head={['Grade', 'Answers', 'Share']} rows={grades.map(row => [row.grade, String(row.count), row.rate])} />
        </Box>
      ) : <Typography sx={{ mt: 2 }} color="text.secondary">This evaluation has no judge grades.</Typography>}
      <Box sx={{ mt: 2 }}>
        <Typography variant="subtitle2">Worst questions</Typography>
        {worst.length === 0 ? <Typography color="text.secondary">None.</Typography> : (
          <ValueTable
            caption="Worst questions" head={['Question', 'Outcome', 'Grade']}
            rows={worst.map(row => [row.id, row.outcome, row.grade])}
          />
        )}
      </Box>
      <Box sx={{ mt: 2 }}>
        <Typography variant="subtitle2">Unscored groups</Typography>
        {unscored.length === 0 ? <Typography color="text.secondary">None.</Typography> : (
          <ValueTable
            caption="Unscored groups" head={['Group', 'Questions']}
            rows={unscored.map(row => [row.group, String(row.questions)])}
          />
        )}
      </Box>
      {sample.length > 0 && (
        <Box sx={{ mt: 2 }}>
          <Typography variant="subtitle2">Answers for a person to check</Typography>
          <ValueTable
            caption="Review sample" head={['Question', 'Approved answer', 'Answer', 'Grade', 'Reason']}
            rows={sample.map(item => [`${item.group} ${item.client_number}: ${item.question}`, item.approved_answer, item.answer, item.grade, item.reason])}
          />
        </Box>
      )}
    </>
  )
}

function EvaluationScreen({ id }) {
  const [state, setState] = useState({ status: 'loading', evaluation: null, error: null })
  useEffect(() => {
    const controller = new AbortController()
    apiGet(`/evaluations/${id}`, { signal: controller.signal })
      .then(evaluation => setState({ status: 'ready', evaluation, error: null }))
      .catch(error => {
        if (error.name === 'AbortError') return
        setState({ status: 'error', evaluation: null, error: loadError(error, 'Could not load the evaluation. Try again in a moment.') })
      })
    return () => controller.abort()
  }, [id])
  const { evaluation } = state
  return (
    <Box component="section" aria-labelledby="eval-h">
      <PageHeader
        id="eval-h" title={`Evaluation #${id}`}
        description={evaluation ? `Run #${evaluation.run_id} against gold set #${evaluation.gold_set_id} · ${formatDate(evaluation.created_at)}` : undefined}
        action={evaluation?.compared_to_evaluation_id
          ? <Button variant="outlined" component="a" href={`#evaluations/compare?a=${evaluation.compared_to_evaluation_id}&b=${evaluation.id}`}>Compare with the previous</Button> : null}
      />
      <Link href="#evaluations" sx={{ display: 'inline-block', mb: 2 }}>All evaluations</Link>
      {state.status === 'loading' && <Loading text="Loading evaluation" />}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {state.status === 'ready' && <Paper variant="outlined" sx={{ p: 3 }}><ScoreTables scores={evaluation.scores} /></Paper>}
    </Box>
  )
}

// ---------------------------------------------------------------- compare

function CompareScreen({ a, b }) {
  const [state, setState] = useState({ status: 'loading', answer: null, error: null })
  useEffect(() => {
    const controller = new AbortController()
    apiGet(`/evaluations/compare?a=${a}&b=${b}`, { signal: controller.signal })
      .then(answer => setState({ status: 'ready', answer, error: null }))
      .catch(error => {
        if (error.name === 'AbortError') return
        // The server refuses two gold sets with its own text, which the page shows as it came.
        setState({ status: 'error', answer: null, error: error.status === 400 ? error.message : loadError(error, 'Could not compare the evaluations. Try again in a moment.') })
      })
    return () => controller.abort()
  }, [a, b])
  const { answer } = state
  const questions = answer ? questionRows(answer) : null
  return (
    <Box component="section" aria-labelledby="compare-h">
      <PageHeader id="compare-h" title={`Evaluation #${a} and #${b}`} description="The same gold set, side by side. A change shows the second evaluation minus the first." />
      <Link href="#evaluations" sx={{ display: 'inline-block', mb: 2 }}>All evaluations</Link>
      {state.status === 'loading' && <Loading text="Loading the comparison" />}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {state.status === 'ready' && (
        <Paper variant="outlined" sx={{ p: 3 }}>
          {answer.notes.map(note => <Alert key={note} severity="warning" variant="outlined" sx={{ mb: 1 }}>{note}</Alert>)}
          <ValueTable
            caption="Metrics" head={['Metric', `#${a}`, `#${b}`, 'Change']}
            rows={compareRows(answer).map(row => [row.label, row.a, row.b, row.change])}
          />
          <Typography sx={{ mt: 2 }} variant="subtitle2">Questions that changed</Typography>
          <Typography color="text.secondary">{questions.summary}</Typography>
          {questions.rows.length > 0 && (
            <ValueTable
              caption="Questions that changed" head={['Question', 'Change', `#${a}`, `#${b}`]}
              rows={questions.rows.map(row => [row.id, row.change, row.a, row.b])}
            />
          )}
        </Paper>
      )}
    </Box>
  )
}

export default function EvaluationsPage({ me, view, id, a, b }) {
  if (!me?.is_admin) {
    return <Alert severity="info" variant="outlined">Only project admins can open the evaluations.</Alert>
  }
  if (view === 'evaluation') return <EvaluationScreen key={id} id={id} />
  if (view === 'compare') return <CompareScreen key={`${a}-${b}`} a={a} b={b} />
  return <EvaluationHome />
}
