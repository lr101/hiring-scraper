import { useState } from 'react'
import type { JobDirection } from './profile'
import { newJobDirection } from './profile'

const MAX_DIRECTIONS = 5
const listed = (value: string) => value.split(',').map(term => term.trim()).filter(Boolean)

export function TermsInput({ value, placeholder, onChange }: { value: string[]; placeholder: string; onChange: (terms: string[]) => void }) {
  const [draft, setDraft] = useState(value.join(', '))
  return <input value={draft} placeholder={placeholder} onChange={event => { setDraft(event.target.value); onChange(listed(event.target.value)) }} />
}

export default function JobDirections({ directions, onChange }: { directions: JobDirection[]; onChange: (directions: JobDirection[]) => void }) {
  const [openId, setOpenId] = useState('')
  function add() {
    const direction = newJobDirection()
    setOpenId(direction.id)
    onChange([...directions, direction])
  }
  const update = (id: string, change: Partial<JobDirection>) =>
    onChange(directions.map(direction => direction.id === id ? { ...direction, ...change } : direction))
  return <fieldset className="profile-section"><legend>Other directions</legend>
    <p className="muted">For fields that interest you but don’t match your CV yet. Radius searches for these jobs too, lifts them in your list, and writes a cover letter that explains why you want to switch and why it can work.</p>
    {directions.map(direction => <details className="profile-evidence-row" key={direction.id} open={openId === direction.id} onToggle={event => {
      const isOpen = event.currentTarget.open
      setOpenId(current => isOpen ? direction.id : current === direction.id ? '' : current)
    }}>
      <summary>{direction.name || 'New direction'} <small>{direction.titles.length ? direction.titles.slice(0, 3).join(', ') : 'No job titles yet'}</small></summary>
      <label>Direction name<input maxLength={80} value={direction.name} placeholder="e.g. Cyber security" onChange={event => update(direction.id, { name: event.target.value })} /></label>
      <label>Job titles or topics <small>Separate with commas. A job belongs here when its title contains one of them.</small>
        <TermsInput value={direction.titles} placeholder="e.g. Informationssicherheit, ISMS, Cyber Security" onChange={titles => update(direction.id, { titles })} /></label>
      <label>Leave out titles containing <small>Separate with commas. These jobs are treated like any other job.</small>
        <TermsInput value={direction.excluded_titles} placeholder="e.g. Engineer, Penetration Tester" onChange={excluded_titles => update(direction.id, { excluded_titles })} /></label>
      <label>Why this field interests you <small>In your own words. Cover letters use only what you write here as your reason.</small>
        <textarea rows={4} maxLength={1500} value={direction.motivation} onChange={event => update(direction.id, { motivation: event.target.value })} /></label>
      <label>Cover letter instructions <small>How letters for this direction should differ from your usual ones.</small>
        <textarea rows={4} maxLength={3000} value={direction.letter_instructions} onChange={event => update(direction.id, { letter_instructions: event.target.value })} /></label>
      <div className="profile-row-actions"><button type="button" className="text-button text-danger" onClick={() => onChange(directions.filter(row => row.id !== direction.id))}>Remove direction</button></div>
    </details>)}
    {directions.length < MAX_DIRECTIONS && <button type="button" className="secondary-button profile-add-button" onClick={add}>Add a direction</button>}
  </fieldset>
}
