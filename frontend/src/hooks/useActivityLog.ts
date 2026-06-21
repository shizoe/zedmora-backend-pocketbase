import { useState, useEffect } from 'react'
import {
  collection, query, orderBy, limit, onSnapshot,
  type QuerySnapshot, type DocumentData,
} from 'firebase/firestore'
import { db } from '@/lib/firebase'
import type { ActivityEvent } from '@/types'

export function useActivityLog(limitCount = 100) {
  const [events,  setEvents]  = useState<ActivityEvent[]>([])
  const [loading, setLoading] = useState(true)
  const [error,   setError]   = useState<Error | null>(null)

  useEffect(() => {
    const q = query(
      collection(db, 'activity_log'),
      orderBy('timestamp', 'desc'),
      limit(limitCount),
    )

    const unsub = onSnapshot(
      q,
      (snap: QuerySnapshot<DocumentData>) => {
        setEvents(
          snap.docs.map(d => ({ id: d.id, ...d.data() } as ActivityEvent)),
        )
        setLoading(false)
      },
      (err: Error) => {
        setError(err)
        setLoading(false)
      },
    )

    return unsub
  }, [limitCount])

  return { events, loading, error }
}
