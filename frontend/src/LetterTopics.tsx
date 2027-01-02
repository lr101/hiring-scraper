import { useState } from 'react'
import type { LetterTopic } from './profile'
import { newLetterTopic } from './profile'
import { TermsInput } from './JobDirections'

const MAX_TOPICS = 5

export default function LetterTopics({ topics, onChange }: { topics: LetterTopic[]; onChange: (topics: LetterTopic[]) => void }) {
  const [openId, setOpenId] = useState('')
  const update = (id: string, change: Partial<LetterTopic>) =>
    onChange(topics.map(topic => topic.id === id ? { ...topic, ...change } : topic))
  function add() {
    const topic = newLetterTopic()
    setOpenId(topic.id)
    onChange([...topics, topic])
  }
  return <fieldset className="profile-section"><legend>Letter topics</legend>
    <p className="muted">Knowledge that only some employers ask for, such as working with AI. When a job asks for it, the cover letter mentions it early. Other letters leave it out.</p>
    {topics.map(topic => <details className="profile-evidence-row" key={topic.id} open={openId === topic.id} onToggle={event => {
      const isOpen = event.currentTarget.open
      setOpenId(current => isOpen ? topic.id : current === topic.id ? '' : current)
    }}>
      <summary>{topic.name || 'New topic'} <small>{topic.keywords.length ? topic.keywords.slice(0, 3).join(', ') : 'No words yet'}</small></summary>
      <label>Topic name<input maxLength={80} value={topic.name} placeholder="e.g. Working with AI" onChange={event => update(topic.id, { name: event.target.value })} /></label>
      <label>Words in the job posting <small>Separate with commas. The topic is used when the tasks or requirements contain one of them.</small>
        <TermsInput value={topic.keywords} placeholder="e.g. KI, AI, LLM" onChange={keywords => update(topic.id, { keywords })} /></label>
      <label>What you have done with it <small>Only true facts. Letters may use everything you write here.</small>
        <textarea rows={4} maxLength={2000} value={topic.facts} onChange={event => update(topic.id, { facts: event.target.value })} /></label>
      <label>Cover letter instructions <small>Optional, for example what to mention first.</small>
        <textarea rows={3} maxLength={2000} value={topic.instructions} onChange={event => update(topic.id, { instructions: event.target.value })} /></label>
      <div className="profile-row-actions"><button type="button" className="text-button text-danger" onClick={() => onChange(topics.filter(row => row.id !== topic.id))}>Remove topic</button></div>
    </details>)}
    {topics.length < MAX_TOPICS && <button type="button" className="secondary-button profile-add-button" onClick={add}>Add a topic</button>}
  </fieldset>
}
