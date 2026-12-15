import {createRoot} from 'react-dom/client'
import {MemoryRouter} from 'react-router-dom'
import Form from '@/pages/OneClickCVE'
import Usage from '@/pages/TokenUsage'
createRoot(document.body).render(<MemoryRouter>{location.pathname==='/form'?<Form/>:<Usage/>}</MemoryRouter>)
