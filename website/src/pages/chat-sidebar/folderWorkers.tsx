/** The conductor mode workers filed in a folder that the list leaves out
 *  (`crewModeView`): their conductor's Board lists them, so the folder row says how
 *  many there are and which conductor to open, beside the count of what it draws. */
import { WorkersElsewhereMark } from '../../components/crew/CrewModeMarks'
import { fmtList, fmtNumber } from '../../i18n/format'
import { i18nT } from '../../i18n/t'
import { workersUnderListedRoots } from '../../lib/crewMode'
import type { ChatFolder } from '../../types'
import { sessionDisplayTitle } from '../../utils/sessionDisplayTitle'
import type { Slot } from './types'

/** Folder id -> the conductor of each left-out worker filed directly in it, one entry
 *  per worker, so a conductor repeats and the length is the number of workers. */
export type FolderWorkers = ReadonlyMap<string, readonly Slot[]>
export const NO_FOLDER_WORKERS: FolderWorkers = new Map()

export function indexFolderWorkers(rows: readonly Slot[], listed: readonly Slot[]): FolderWorkers {
  const index = new Map<string, Slot[]>()
  for (const { worker, root } of workersUnderListedRoots(rows, listed)) {
    if (!worker.folder_id) continue
    index.set(worker.folder_id, [...(index.get(worker.folder_id) ?? []), root])
  }
  return index
}

/** The entries of `folder`, plus those of every folder `childrenOf` reaches when it is
 *  given. `seen` guards against a `parent_id` cycle on disk. */
export function conductorsOfFolder(
  folder: ChatFolder, workers: FolderWorkers, childrenOf?: (f: ChatFolder) => readonly ChatFolder[], seen = new Set<string>(),
): readonly Slot[] {
  if (workers.size === 0 || seen.has(folder.id)) return []
  seen.add(folder.id)
  const own = workers.get(folder.id) ?? []
  return childrenOf ? [...own, ...childrenOf(folder).flatMap(f => conductorsOfFolder(f, workers, childrenOf, seen))] : own
}

/** One title per conductor, however many of its workers are here. */
const conductorNames = (conductors: readonly Slot[]) =>
  fmtList([...new Map(conductors.map(c => [c.key, sessionDisplayTitle(c)])).values()])

/** How many workers and which sessions run them, or '' when there are none. */
export function folderWorkersLabel(conductors: readonly Slot[]): string {
  if (conductors.length === 0) return ''
  return i18nT('pages.chatSidebar.folder_workers_elsewhere', { count: conductors.length, n: fmtNumber(conductors.length), names: conductorNames(conductors) })
}

/** The folder row's "+N in <conductor>" mark, drawn before the count, or nothing. */
export function FolderWorkersMark({ conductors }: { conductors: readonly Slot[] }) {
  if (conductors.length === 0) return null
  const text = i18nT('pages.chatSidebar.folder_workers_mark', { n: fmtNumber(conductors.length), names: conductorNames(conductors) })
  return <WorkersElsewhereMark text={text} label={folderWorkersLabel(conductors)} />
}
