import { useEffect, useState, type CSSProperties, type KeyboardEvent } from 'react'
import { labelStyle, ghostBtnStyle } from '../lib/styles'
import {
  deleteIngredient,
  fetchIngredientRegistry,
  mergeIngredient,
  updateIngredient,
  type IngredientRegistry,
  type RegistryIngredient,
} from './lib/api'

const inputStyle: CSSProperties = {
  padding: '6px 8px',
  border: '1px solid #e5e7eb',
  fontSize: 14,
  fontFamily: 'inherit',
  outline: 'none',
  borderRadius: 0,
  flex: 1,
  minWidth: 120,
}

const selectStyle: CSSProperties = { ...inputStyle, flex: 'none', minWidth: 0, maxWidth: 170, fontSize: 12, padding: '4px 6px', background: '#fff' }
const rowStyle: CSSProperties = { display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 12, padding: '8px 0', borderBottom: '1px solid #f3f4f6' }
const metaStyle: CSSProperties = { fontSize: 11, color: '#9ca3af' }
const sectionStyle: CSSProperties = { border: '1px solid #e5e7eb', borderRadius: 0, padding: 16, display: 'flex', flexDirection: 'column', gap: 4 }
const OTHER = 'Other'

const plural = (n: number) => `${n} recipe${n === 1 ? '' : 's'}`
const needsSorting = (i: RegistryIngredient) => i.store_section === OTHER || !i.food_type

type Mode = { id: number; kind: 'edit'; name: string; aliases: string } | { id: number; kind: 'merge'; into: string }

// Canonical ingredient list: section and type save on pick; Edit changes name and aliases (a rename
// keeps the old name as an alias); Merge folds one into another. `onChanged` lets the Recipe Box
// reload, since renames and merges change what recipes show.
export default function IngredientEditor({ onChanged }: { onChanged: () => void }) {
  const [registry, setRegistry] = useState<IngredientRegistry | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [filter, setFilter] = useState('')
  const [mode, setMode] = useState<Mode | null>(null)

  useEffect(() => {
    fetchIngredientRegistry().then(setRegistry).catch((e) => setError((e as Error).message))
  }, [])

  const run = async (write: Promise<IngredientRegistry>) => {
    setError(null)
    try {
      setRegistry(await write)
      setMode(null)
      onChanged()
    } catch (e) {
      setError((e as Error).message)
    }
  }

  if (!registry) return error ? <div style={{ color: '#b91c1c', fontSize: 13 }}>{error}</div> : null

  const all = registry.ingredients
  const q = filter.trim().toLowerCase()
  const shown = q ? all.filter((i) => [i.name, ...i.aliases].some((n) => n.includes(q))) : all
  const groups: [string, RegistryIngredient[]][] = [
    ['Needs sorting', shown.filter(needsSorting)],
    ...registry.sections.map((s): [string, RegistryIngredient[]] => [s, shown.filter((i) => i.store_section === s && !needsSorting(i))]),
  ]

  const saveEdit = (m: Extract<Mode, { kind: 'edit' }>) =>
    run(updateIngredient(m.id, { name: m.name, aliases: m.aliases.split(',').map((a) => a.trim()).filter(Boolean) }))

  const saveMerge = (ing: RegistryIngredient, intoName: string) => {
    const into = all.find((i) => i.name === intoName.trim().toLowerCase() && i.id !== ing.id)
    if (!into) return setError(`“${intoName}” isn't an ingredient.`)
    const note = ing.recipe_count ? ` ${plural(ing.recipe_count)} will use “${into.name}”;` : ''
    if (window.confirm(`Merge “${ing.name}” into “${into.name}”?${note} “${ing.name}” becomes an alias. “${into.name}” keeps its aisle and type.`))
      run(mergeIngredient(ing.id, into.id))
  }

  const keys = (save: () => void) => (e: KeyboardEvent) => {
    if (e.key === 'Enter') save()
    if (e.key === 'Escape') setMode(null)
  }

  const row = (ing: RegistryIngredient) => {
    if (mode?.id === ing.id && mode.kind === 'edit')
      return (
        <div key={ing.id} style={rowStyle}>
          <input style={inputStyle} autoFocus value={mode.name} onChange={(e) => setMode({ ...mode, name: e.target.value })} onKeyDown={keys(() => saveEdit(mode))} />
          <input
            style={inputStyle}
            placeholder="aliases, comma-separated"
            value={mode.aliases}
            onChange={(e) => setMode({ ...mode, aliases: e.target.value })}
            onKeyDown={keys(() => saveEdit(mode))}
          />
          <button style={ghostBtnStyle} onClick={() => saveEdit(mode)}>Save</button>
          <button style={ghostBtnStyle} onClick={() => setMode(null)}>Cancel</button>
        </div>
      )
    if (mode?.id === ing.id && mode.kind === 'merge')
      return (
        <div key={ing.id} style={rowStyle}>
          <span style={{ fontSize: 14 }}>Merge “{ing.name}” into</span>
          <input
            style={inputStyle}
            autoFocus
            list="dinner-ingredient-registry"
            value={mode.into}
            onChange={(e) => setMode({ ...mode, into: e.target.value })}
            onKeyDown={keys(() => saveMerge(ing, mode.into))}
          />
          <button style={ghostBtnStyle} disabled={!mode.into.trim()} onClick={() => saveMerge(ing, mode.into)}>Merge</button>
          <button style={ghostBtnStyle} onClick={() => setMode(null)}>Cancel</button>
        </div>
      )
    const meta = [plural(ing.recipe_count), ing.aliases.length > 0 && `also ${ing.aliases.join(', ')}`, ing.fdc_id && 'FDC'].filter(Boolean).join(' · ')
    return (
      <div key={ing.id} style={rowStyle}>
        <span style={{ flex: 1, minWidth: 140, fontSize: 14, overflowWrap: 'anywhere' }}>
          {ing.name}
          <span style={metaStyle}> · {meta}</span>
        </span>
        <select style={selectStyle} value={ing.store_section} onChange={(e) => run(updateIngredient(ing.id, { store_section: e.target.value }))}>
          {registry.sections.map((s) => (
            <option key={s} value={s}>{s}</option>
          ))}
        </select>
        <select style={selectStyle} value={ing.food_type ?? ''} onChange={(e) => run(updateIngredient(ing.id, { food_type: e.target.value || null }))}>
          <option value="">no type</option>
          {registry.food_types.map((t) => (
            <option key={t} value={t}>{t}</option>
          ))}
        </select>
        <button style={ghostBtnStyle} onClick={() => setMode({ id: ing.id, kind: 'edit', name: ing.name, aliases: ing.aliases.join(', ') })}>
          Edit
        </button>
        <button style={ghostBtnStyle} onClick={() => setMode({ id: ing.id, kind: 'merge', into: '' })}>
          Merge
        </button>
        <button
          style={{ ...ghostBtnStyle, color: ing.recipe_count ? '#e5e7eb' : '#9ca3af', cursor: ing.recipe_count ? 'default' : 'pointer' }}
          disabled={ing.recipe_count > 0}
          title={ing.recipe_count ? `Used in ${plural(ing.recipe_count)}: merge instead` : undefined}
          onClick={() => {
            if (window.confirm(`Delete “${ing.name}”? No recipe uses it.`)) run(deleteIngredient(ing.id))
          }}
        >
          Delete
        </button>
      </div>
    )
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <datalist id="dinner-ingredient-registry">
        {all.map((i) => (
          <option key={i.id} value={i.name} />
        ))}
      </datalist>

      <input style={{ ...inputStyle, flex: 'none' }} placeholder="filter ingredients" value={filter} onChange={(e) => setFilter(e.target.value)} />

      {error && <div style={{ color: '#b91c1c', fontSize: 13 }}>{error}</div>}

      {groups.map(
        ([group, mine]) =>
          mine.length > 0 && (
            <div key={group} style={sectionStyle}>
              <span style={labelStyle}>
                {group} · {mine.length}
              </span>
              {mine.map(row)}
            </div>
          ),
      )}
      {shown.length === 0 && <div style={metaStyle}>No ingredient matches “{filter}”.</div>}
    </div>
  )
}
