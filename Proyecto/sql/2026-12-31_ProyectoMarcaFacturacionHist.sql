-- Proyectos que alguna vez tuvieron la marca "seguimiento de datos de facturación" (ver ProyectoMarcaFacturacion).
-- Una fila por proyecto, con su primera activación. No se borra al desmarcar ni al ingresar datos de facturación.
-- Solo la usa el visor para mostrar "Reactivar": la marca activa que leen los robots sigue siendo ProyectoMarcaFacturacion.
IF OBJECT_ID('dbo.ProyectoMarcaFacturacionHist', 'U') IS NULL
CREATE TABLE dbo.ProyectoMarcaFacturacionHist (
    IdProyecto numeric(10,0) NOT NULL CONSTRAINT PK_ProyectoMarcaFacturacionHist PRIMARY KEY,
    Usuario    nvarchar(150) NOT NULL,
    Fecha      datetime      NOT NULL
);
-- Marcas activas al crear la tabla (activaciones reales). No marca ningún proyecto. Se puede volver a ejecutar.
EXEC('INSERT INTO dbo.ProyectoMarcaFacturacionHist (IdProyecto, Usuario, Fecha)
      SELECT m.IdProyecto, m.Usuario, m.Fecha FROM dbo.ProyectoMarcaFacturacion m
      WHERE NOT EXISTS (SELECT 1 FROM dbo.ProyectoMarcaFacturacionHist h WHERE h.IdProyecto = m.IdProyecto)');
