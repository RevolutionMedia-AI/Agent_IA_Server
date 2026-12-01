# Invitaciones de equipo

Las invitaciones requieren PostgreSQL y las migraciones `034` y `035`. El arranque existente aplica las migraciones. La migración `035` conserva cada cuenta anterior en su propia organización: no combina cuentas por dominio. El propietario de los datos existentes se usa como identificador de recursos durante la transición.

## Variables del backend

- `DATABASE_URL`: conexión a PostgreSQL.
- `FRONTEND_ORIGIN`: origen HTTPS público del frontend, por ejemplo `https://app.example.com`, sin ruta.
- `RESEND_API_KEY`: clave privada de Resend.
- `RESEND_FROM`: remitente autorizado en Resend, por ejemplo `VoiceMedia <invitaciones@example.com>`.
- `ADMIN_USER_IDS`: lista opcional de identificadores autorizados a crear invitaciones, separados por comas. Si no está definida, se autoriza al administrador inicial `user-admin-001` únicamente cuando conserva el rol `admin` en la base de datos. Una lista definida, incluso vacía, reemplaza ese valor predeterminado. Cada invitador debe ser además Owner de su organización y tener correo `@revolutionmedia.ai`.
- `CREDENTIAL_ENCRYPTION_KEY`: clave Fernet estable y compartida por las réplicas del backend. Además de cifrar credenciales, autentica el contexto de las llamadas de voz. Cambiarla invalida los datos cifrados anteriores y los contextos de llamada en curso.

El botón Invite aparece para los usuarios que cumplen esas condiciones. El servidor valida nuevamente los permisos. La invitación dura 24 horas y su token se guarda como hash. La aceptación requiere una acción explícita y una contraseña de al menos 12 caracteres; el token solo se consume si la transacción completa tiene éxito.

## Roles

| Rol | Agentes | Llamadas y telefonía | Integraciones | Invitaciones |
| --- | --- | --- | --- | --- |
| Owner | Lectura y cambios | Lectura y cambios | Lectura y cambios | Si pertenece al dominio interno y está autorizado en `ADMIN_USER_IDS` o es el administrador inicial predeterminado |
| Manager | Lectura y cambios | Lectura y cambios | Lectura y cambios | No |
| QA Lead | Lectura | Lectura | Lectura | No |
| Operator | Lectura | Lectura | Sin acceso | No |

Los usuarios externos reciben una organización nueva y el rol Owner. Los usuarios internos se unen a la organización del administrador que los invita. Las cuentas existentes del dominio interno no se fusionan automáticamente; la organización seleccionada es la del administrador autorizado que envía la invitación.

El canal de audio también exige la firma `X-Twilio-Signature` del WebSocket y un contexto firmado generado por un webhook de voz válido. Antes de una prueba en Railway, se debe comprobar con una llamada real que el proxy conserva esa cabecera y que `PUBLIC_URL` coincide con el dominio público del backend.
