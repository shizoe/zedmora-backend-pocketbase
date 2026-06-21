/**
 * Firebase JS SDK initialisation for the Zedmora dashboard.
 *
 * Configuration is read from VITE_ environment variables.
 * For local development copy .env.example → .env.local and fill in values.
 * In tests, the entire firebase/app and firebase/firestore modules are mocked
 * via vi.mock() in src/test/setup.ts so no real connection is made.
 */
import { initializeApp, getApps, getApp, type FirebaseApp } from 'firebase/app'
import { getFirestore, type Firestore } from 'firebase/firestore'

const firebaseConfig = {
  apiKey:            import.meta.env.VITE_FIREBASE_API_KEY            ?? '',
  authDomain:        import.meta.env.VITE_FIREBASE_AUTH_DOMAIN        ?? '',
  projectId:         import.meta.env.VITE_FIREBASE_PROJECT_ID         ?? 'zedmora-dev',
  storageBucket:     import.meta.env.VITE_FIREBASE_STORAGE_BUCKET     ?? '',
  messagingSenderId: import.meta.env.VITE_FIREBASE_MESSAGING_SENDER_ID ?? '',
  appId:             import.meta.env.VITE_FIREBASE_APP_ID             ?? '',
}

// Singleton pattern: reuse existing app when HMR re-runs this module.
const app: FirebaseApp =
  getApps().length === 0 ? initializeApp(firebaseConfig) : getApp()

export const db: Firestore = getFirestore(app)
