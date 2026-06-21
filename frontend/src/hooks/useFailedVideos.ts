import { useState, useEffect } from 'react'
import {
  collection, query, orderBy, limit, onSnapshot,
  type QuerySnapshot, type DocumentData,
} from 'firebase/firestore'
import { db } from '@/lib/firebase'
import type { FailedVideo } from '@/types'

export function useFailedVideos(limitCount = 200) {
  const [videos,  setVideos]  = useState<FailedVideo[]>([])
  const [loading, setLoading] = useState(true)
  const [error,   setError]   = useState<Error | null>(null)

  useEffect(() => {
    const q = query(
      collection(db, 'failed_videos'),
      orderBy('failed_at', 'desc'),
      limit(limitCount),
    )

    const unsub = onSnapshot(
      q,
      (snap: QuerySnapshot<DocumentData>) => {
        setVideos(
          snap.docs.map(d => ({ video_id: d.id, ...d.data() } as FailedVideo)),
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

  return { videos, loading, error }
}
